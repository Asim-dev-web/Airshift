"""Long-lived Airshift engine. The WPF UI talks over private stdin/stdout pipes."""
import asyncio
import json
import re
import secrets
import sys
import threading
import time
from functools import partial
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import controls
from controls import Refused
import models
import browser
import pythoncom

INPUT_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="windows-input",
                                  initializer=partial(pythoncom.CoInitializeEx, 0))
STOP = re.compile(r"(?:stop|cancel|abort|drop it|never mind|nevermind|stop it)[.! ]*", re.I)
PRIVATE = re.compile(r"\b(?:incognito|inprivate|private (?:browsing|mode|window|tab))\b", re.I)
MAXIMIZE = re.compile(r"\bmaximi[sz]e\b", re.I)
PROVIDERS = "|".join(map(re.escape, controls.SEARCH_PROVIDERS))
ROUTINE = re.compile(
    r"^(?:please\s+)?(?P<resize>maximi[sz]e(?:\s+(?:the|this|my))?"
    r"(?:\s+(?:chrome|browser))?(?:\s+(?:screen|window|tab))?)?"
    r"(?:\s*[,;.]?\s*(?:and\s+)?(?:then\s+)?(?:please\s+)?"
    rf"(?:search|look up)\s+(?:(?P<site>{PROVIDERS})\s+)?(?:for\s+)?"
    rf"(?P<query>.+?)(?:\s+on\s+(?P<end_site>{PROVIDERS}))?)?[.!]?$", re.I)


def routine_request(request):
    """Recognize just a resize, a literal search, or both in sequence."""
    if PRIVATE.search(request):
        return None
    match = ROUTINE.fullmatch(request.strip())
    if not match or not (match["resize"] or match["query"]):
        return None
    query = (match["query"] or "").strip().strip("\"'“”")
    if len(query) > 300 or re.search(r"[,;]|\b(?:then|and)\b", query, re.I):
        return None
    return bool(match["resize"]), query, (match["site"] or match["end_site"] or "").lower()


def emit(event, **payload):
    print(json.dumps({"event": event, **payload}), flush=True)


def status(text):
    emit("status", text=text)


async def windows_call(function, *args):
    return await asyncio.get_running_loop().run_in_executor(INPUT_THREAD, function, *args)


class Task:
    def __init__(self, session, command="", audio=None):
        self.session = session
        self.command = command
        self.audio = audio if audio is not None else []
        self.voice = audio is not None
        self.speech_ended = False
        self.spoken = ""
        self.running = True
        self.cancelled = threading.Event()
        self.reviewing = False
        self.sequence = self.shared = self.attempts = self.last_action = 0
        self.frames = deque(maxlen=6)
        self.initial_view = None
        self.steps = deque(maxlen=14)
        self.report = ""
        self.failures = 0
        self.replans = 0
        self.private = False
        self.opened = set()
        self.maximized = set()
        self.searched = set()
        self.visual_search = False
        self.reviewed = []
        self.completed_waits = 0
        self.inventory = None
        self.before = None
        self.stalls = 0
        self.stationary_scrolls = 0
        self.check_navigation = False

    def check(self):
        if self.cancelled.is_set() or self.session.current is not self:
            raise Refused("Cancelled.")

    def context(self):
        return {"conversation": list(self.session.memory),
                "page_links": self.inventory.describe() if self.inventory else {},
                "current_request": self.command or "Live microphone audio",
                "this_task": list(self.steps)}

    def stop_requested(self):
        return STOP.fullmatch(self.spoken) is not None

    async def observe(self):
        self.check()
        number = self.sequence + 1
        view = await asyncio.to_thread(controls.capture, number, self.session.ui_pid)
        self.check()
        self.sequence = number
        self.frames.append(view)
        emit("view", number=number)
        return view

    def finish(self, report):
        self.check()
        self.report = report
        self.running = False
        self.frames.clear()
        emit("result", text=report)

    def play(self, audio):
        self.check()
        if self.session.mic:
            self.session.mic.play(audio)

    async def review(self, info):
        token = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        self.session.pending = (token, future)
        self.reviewing = True
        emit("review", token=token, **info)
        try:
            try:
                async with asyncio.timeout(60):
                    allowed = await future
            except TimeoutError:
                raise Refused("Approval expired. No action was taken.") from None
            if not allowed:
                raise Refused("Declined. Task stopped.")
        finally:
            if self.session.pending and self.session.pending[0] == token:
                self.session.pending = None
                emit("dismiss", token=token)
            self.reviewing = False
        self.check()
        status("Approved. Checking the target…")
        await asyncio.sleep(.25)

    def prevent_repeat(self, view, action):
        """A changed or repeated action never inherits a grant or triggers a prompt loop."""
        kind = action["action"]
        if kind == "scroll":
            return
        point = view.point(action) if kind == "click" else None
        value = "" if point else action.get("value", "")
        identity = (view.window, kind, value)
        for prior, location in self.reviewed:
            if prior != identity:
                continue
            if not point or max(abs(a - b) for a, b in zip(point, location)) <= 28:
                raise Refused("Paused a repeated action. Check the target before continuing.")
        self.reviewed.append((identity, point))

    def skipped(self, name, error, reviewed=False):
        # Only called for pre-input changes. An issued click never loses its guard.
        if reviewed:
            self.reviewed.pop()
        self.replans += 1
        if self.replans > 2:
            raise Refused("The target keeps changing. Try again after it settles.")
        self.inventory = None
        self.last_action = self.sequence
        self.steps.append(f"Skipped {name} before input. {error} Locate the target again on a fresh view.")
        status("Target changed. Checking the new view…")
        return {"status": "skipped", "instruction": self.steps[-1]}

    def evaluate(self, view):
        previous = self.before
        if previous is None:
            return {}
        self.before = None
        changed = previous.window != view.window or previous.title != view.title
        delta = controls.difference(previous.image, view.image)
        if changed or delta >= 1 or (self.inventory and self.inventory.moved):
            self.stationary_scrolls = 0
        if changed:
            self.inventory = None
        return {"previous_view": previous.number, "window_or_title_changed": changed,
                "visible_change": "small or none" if delta < 1 else "detected",
                "check": "Compare the outcome to the goal. A screen change alone does not prove success."}

    async def page_step(self, view, action):
        name = action["action"]
        handle = view.window
        if name in ("inspect", "scroll"):
            status("Reading page links…" if name == "inspect" else "Scrolling and checking the page…")
            down = action.get("value") == "down" if name == "scroll" else None
            point = view.point(action) if name == "scroll" else None
            try:
                self.inventory = await windows_call(browser.inspect, handle, self.check, down, point)
            except controls.Changed as error:
                return self.skipped(name, error)
            result = f"Read {len(self.inventory.links)} links."
            if name == "scroll":
                movement = {True: "Page moved.", False: "Outer page did not move. Check panel or edge.",
                            None: "Check the new view for movement."}[self.inventory.moved]
                result = f"Scrolled {action['value']}. {movement} {result}"
            if self.inventory.links:
                result += (" If locating or comparing items, use reveal on the chosen reference before done. "
                           "Use follow instead if the user asked to open it. Other links may be offscreen.")
            else:
                result += " Use visible controls or wait if loading."
        else:
            inventory = self.inventory
            reference = str(action.get("value", ""))
            if not inventory or inventory.handle != handle or reference not in inventory.links:
                return self.skipped(name, "Missing or expired reference. Inspect again if still needed.")
            else:
                link = inventory.links[reference]
                status("Locating the selected link…")
                reviewed = False
                try:
                    await windows_call(browser.locate, inventory, link, self.check)
                    if name == "follow":
                        self.prevent_repeat(view, dict(action, value=link.url))
                        reviewed = True
                        await self.review({"title": "Open this link", "handle": handle,
                                           "detail": link.title[:180] + "\n" + link.url})
                        result = await windows_call(browser.follow, inventory, link, self.check)
                        self.check_navigation = True
                        result += (" Link clicked once. Check the destination now. Choose done if that "
                                   "completes the task, wait for loading or further steps, or ask if unsure.")
                    else:
                        result = "Revealed the link without clicking."
                    self.inventory = None
                    result += " Selected item: " + json.dumps(dict(link.summary, visible=True), ensure_ascii=False)
                except controls.Changed as error:
                    return self.skipped(name, error, reviewed)
        self.check()
        self.last_action = self.sequence
        self.steps.append(result)
        if name != "inspect":
            self.before = view
        return {"status": "observed", "instruction": result,
                "page_links": self.inventory.describe() if self.inventory else {}}

    async def routine_step(self, view, action, request):
        name = action["action"]
        if self.visual_search:
            if name == "search":
                raise Refused("Use the page's search box. No automatic search endpoint was selected.")
            return None
        plan = routine_request(request)
        query = provider = ""
        if plan:
            resize, query, provider = plan
            if resize and not self.maximized:
                name = "maximize"
            elif query and not self.searched and controls.is_chrome(view.window):
                name = "search"
            elif (not query and self.maximized) or self.searched:
                if name == "wait":
                    self.completed_waits += 1
                if name in ("done", "ask") or (name == "wait" and self.completed_waits <= 2):
                    return None
                self.finish(self.steps[-1])
                return {"status": "ended", "report": self.report}
        if name == "maximize":
            if not MAXIMIZE.search(request):
                raise Refused("Maximize requires a window resize request.")
            if view.window in self.maximized:
                raise Refused("That window is already maximized. Stopped a repeated resize.")
            await windows_call(controls.maximize, view, self.session.ui_pid, self.check)
            self.maximized.add(view.window)
            result = "Window maximized and verified. Continue with any remaining steps."
            if plan and not query:
                result = "Window maximized."
        elif name == "search":
            if not plan:
                query = action.get("value", "").strip()
                if not re.search(r"\b(search|look up)\b", request, re.I) or query.casefold() not in request.casefold():
                    raise Refused("Specify the exact search terms in your request.")
                provider = next((site for site in controls.SEARCH_PROVIDERS
                                 if re.search(r"\b" + site + r"\b", request, re.I)), "")
            if not query or len(query) > 300 or not query.isprintable():
                raise Refused("Use a short, single-line search query.")
            if query.casefold() in self.searched:
                raise Refused("Stopped a repeated search.")
            status("Searching in the active Chrome tab…")
            site = await asyncio.wait_for(windows_call(
                controls.search_tab, view, query, provider, self.check), 15)
            if not site:
                self.visual_search = True
                if action["action"] in ("move", "click", "type", "inspect"):
                    return None
                return self.skipped("search", "Use the site's visible search field with click, type and enter.")
            self.searched.add(query.casefold())
            result = f"Verified {site} search for “{query}” in the active tab."
        else:
            return None
        self.check()
        self.inventory = None
        self.before = view
        self.steps.append(result)
        status(result)
        await asyncio.sleep(.55)
        self.last_action = self.sequence
        return {"status": "verified", "instruction": result}

    async def verify_private(self, url):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.check()
            handle = controls.foreground()
            try:
                state = await asyncio.wait_for(windows_call(controls.browser_state, handle), 3)
            except (TimeoutError, OSError):
                state = None
            if state and state[0] and controls.foreground() == handle:
                if not url or controls.same_site(url, state[1]):
                    self.private = True
                    return "Chrome Incognito verified" + (" at the requested site." if url else ".")
            await asyncio.sleep(.35)
        raise Refused("Could not verify the Incognito window and address. Check Chrome before continuing.")

    async def step(self, action):
        self.check()
        action = controls.checked(action)
        request = self.command or self.spoken
        if action["action"] in ("chrome", "navigate") and (self.private or PRIVATE.search(request)):
            action = dict(action, action="incognito",
                          value=action.get("value", "") if action["action"] == "navigate" else "")
        name = action["action"]
        self.attempts += 1
        if self.attempts > 24:
            raise Refused("Step limit reached. Review the screen and send a follow-up.")
        view = next((v for v in self.frames if v.number == action["frame"]), None)
        if (not view or view.number <= self.last_action or time.monotonic() - view.captured > 28
                or (self.voice and view.number > self.shared)):
            self.failures += 1
            if self.failures > 3:
                raise Refused("The model lost track of the screen. Please retry.")
            self.steps.append("Rejected stale frame. Use the newest VIEW number.")
            return {"status": "stale", "instruction": self.steps[-1]}
        self.failures = 0
        if self.check_navigation:
            if name not in ("done", "ask", "wait", "inspect"):
                # Pause when a model tries to interact with a page still loading.
                name = "wait"
                self.steps.append("Did not send more input. Verify the previous navigation or submission.")
            self.check_navigation = False
            if name == "wait":
                await asyncio.sleep(.85)
                self.last_action = self.sequence
                return {"status": "waited", "instruction": self.steps[-1]}
        routine = await self.routine_step(view, action, request)
        if routine is not None:
            return routine
        if name in ("done", "ask"):
            self.finish(action["reason"])
            return {"status": "ended", "report": self.report}
        self.stalls = self.stalls + 1 if name in ("wait", "inspect") else 0
        if self.stalls > 4:
            raise Refused("The task stopped making progress. Check the page and try again.")
        if name == "wait":
            await asyncio.sleep(.85)
            self.last_action = self.sequence
            return {"status": "waited"}
        if name == "scroll":
            self.stationary_scrolls += 1
            if self.stationary_scrolls > 2:
                raise Refused("Scrolling did not move the view. Check the panel or page edge.")
        else:
            self.stationary_scrolls = 0
        if name in ("inspect", "follow", "reveal") or (name == "scroll" and controls.is_chrome(view.window)):
            return await self.page_step(view, action)
        self.inventory = None
        self.last_action = self.sequence
        info = focus = None
        if name in controls.OPEN:
            address = (name, action.get("value", "").rstrip("/"))
            if address in self.opened:
                raise Refused("Chrome already opened that destination. Stopped a duplicate launch.")
        if name != "chrome":
            info, focus = controls.target_details(view, action, self.session.ui_pid)
        approved = False
        native = False
        if name == "click":
            try:
                native = await asyncio.wait_for(windows_call(
                    controls.native_click, view, action, self.check), timeout=5)
                if not native:
                    hovered = await asyncio.to_thread(controls.capture, view.number, self.session.ui_pid)
                    self.check()
                    controls.verify_target(view, hovered, action, self.session.ui_pid, focus)
                    view = hovered
                    info, focus = controls.target_details(view, action, self.session.ui_pid)
            except controls.Changed as error:
                return self.skipped(name, error)
            except TimeoutError:
                raise Refused("Chrome took too long to respond. Check the window and retry.") from None
            self.check()
        if name in controls.REVIEW and not native and not controls.requested_home(action, request):
            if name == "click" and view.window in self.maximized:
                controls.guard_caption(view, action)
            self.prevent_repeat(view, action)
            await self.review(info)
            approved = True
        self.check()
        if not native and name not in controls.OPEN:
            current = await asyncio.to_thread(controls.capture, 0, self.session.ui_pid)
            self.check()
            try:
                controls.verify_target(view, current, action, self.session.ui_pid, focus)
            except controls.Changed as error:
                return self.skipped(name, error, approved and name != "scroll")
        self.check()
        if not native:
            try:
                await windows_call(controls.dispatch, action, view, approved, self.check, request)
            except controls.Changed as error:
                return self.skipped(name, error, approved and name != "scroll")
        self.check()
        self.before = view
        if name in controls.OPEN:
            self.opened.add(address)
        if name == "incognito":
            status("Checking Chrome’s Incognito badge and address…")
            verified = await self.verify_private(action.get("value", ""))
            self.steps.append(verified)
            status(verified)
        detail = name
        if name in controls.POINT:
            detail += f" at {action['x']},{action['y']}"
        if name in ("navigate", "incognito", "scroll", "type"):
            detail += " " + action.get("value", "")[:300]
        self.steps.append(f"Attempted {detail} on VIEW {view.number}. Verify the new screen.")
        if name != "incognito":
            status(f"Checking the result of {name}…")
        if name == "enter":
            self.check_navigation = True
            self.steps.append("Enter was sent once. Do not submit again. Check the new view for results.")
            if controls.is_chrome(view.window):
                deadline = time.monotonic() + 2
                while (time.monotonic() < deadline and controls.foreground() == view.window
                       and controls.win32gui.GetWindowText(view.window)[:180] == view.title):
                    self.check()
                    await asyncio.sleep(.15)
        await asyncio.sleep(.8 if name in controls.OPEN else .38)
        self.last_action = self.sequence
        return {"status": "attempted", "instruction": self.steps[-1]}

    async def text_loop(self, model):
        while self.running:
            view = await self.observe()
            observation = {"frame": view.number, "foreground": view.title}
            if self.before:
                observation["previous_image"] = self.before.encoded()
                observation["evaluation"] = self.evaluate(view)
            observation.update(self.context())
            status(f"Waiting for {model} · view {view.number}")
            action = await asyncio.to_thread(models.text_step, self.session.config["key"],
                                              model, observation, view)
            await self.step(action)

    async def run(self):
        mode = "voice" if self.voice else "text"
        try:
            async with asyncio.timeout(240):
                for index, model in enumerate(self.session.config[mode]):
                    self.check()
                    emit("model", name=model, fallback=bool(index))
                    try:
                        if self.voice:
                            await models.voice_session(self, self.session.config["key"], model)
                        else:
                            await self.text_loop(model)
                        return
                    except models.Unavailable as error:
                        if not self.running:
                            return
                        if index + 1 == len(self.session.config[mode]):
                            raise Refused(f"{error}. All configured {mode} models are unavailable.") from None
                        self.frames.clear()
                        self.spoken = ""
                        status("Reconnecting with the fallback model…")
        except TimeoutError:
            emit("error", text="Time limit reached. The task was stopped.")
        except Refused as error:
            if not self.cancelled.is_set():
                emit("error", text=str(error))
        except Exception as error:
            # Provider errors may contain a request URL with credentials.
            emit("error", text=f"{type(error).__name__} interrupted the task. Check the display, model and connection.")
        finally:
            self.cancelled.set()
            self.frames.clear()
            self.initial_view = None
            self.audio.clear()
            if self.session.current is self:
                self.session.remember(self)
                self.session.current = None
                emit("idle")


class Session:
    def __init__(self):
        self.current = self.job = self.pending = self.mic = None
        self.memory = deque(maxlen=6)
        self.config = None
        self.ui_pid = int(sys.argv[1])

    def remember(self, task):
        request = task.command or task.spoken
        if request or task.steps or task.report:
            self.memory.append({"request": request[:1800],
                                "recent_steps": list(task.steps)[-3:],
                                "result": task.report[:900] or "Interrupted or stopped"})

    def cancel(self, keep=False):
        if self.current:
            self.current.cancelled.set()
            if keep:
                self.remember(self.current)
            self.current = None
            self.job.cancel()
        if self.pending:
            emit("dismiss", token=self.pending[0])
            self.pending = None
        if self.mic:
            self.mic.output.clear()

    def begin(self, text="", audio=None):
        self.cancel(keep=True)
        self.current = Task(self, text, audio)
        emit("busy", voice=audio is not None)
        self.job = asyncio.create_task(self.current.run())

    def speech(self, event, block):
        if event == "begin":
            self.begin(audio=block)
        elif self.current and self.current.voice:
            if event == "audio":
                self.current.audio.append(block)
            else:
                self.current.speech_ended = True
                status("Processing speech…")

    def disable_voice(self, notify=True):
        if self.mic:
            self.mic.close()
            self.mic = None
        if notify:
            emit("mic", on=False)

    def handle(self, data):
        op = data.get("op")
        if op == "start":
            self.config = models.settings(data)
            emit("ready")
        elif self.config is None:
            raise Refused("Configure your API key first.")
        elif op == "text":
            text = data["text"].strip()
            if STOP.fullmatch(text):
                self.handle({"op": "stop"})
            elif 1 <= len(text) <= 3000:
                self.begin(text)
            else:
                raise Refused("Enter a command up to 3,000 characters.")
        elif op == "mic":
            if data.get("on") and not self.mic:
                try:
                    self.mic = models.Voice(asyncio.get_running_loop(), self.speech, status)
                    emit("mic", on=True)
                except Exception:
                    emit("mic", on=False)
                    emit("error", text="Microphone unavailable. Check Windows input permissions or select Text.")
            elif not data.get("on"):
                if self.current and self.current.voice and not self.current.speech_ended:
                    self.current.speech_ended = True
                self.disable_voice()
        elif op == "approve":
            if self.pending and self.pending[0] == data.get("token"):
                future = self.pending[1]
                if not future.done():
                    future.set_result(data.get("allow") is True)
        elif op in ("stop", "reset"):
            self.cancel()
            self.disable_voice()
            if op == "reset":
                self.memory.clear()
            emit("idle")
            status("Context cleared." if op == "reset" else "Stopped. Microphone off.")


async def main():
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue()
    session = Session()

    def read_pipe():
        with open(0, "rb", buffering=0, closefd=False) as pipe:
            for line in pipe:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=read_pipe, daemon=True).start()
    try:
        while line := await queue.get():
            try:
                data = json.loads(line)
                if data.get("op") == "quit":
                    break
                session.handle(data)
            except Refused as error:
                emit("error", text=str(error))
            except (ValueError, KeyError, TypeError):
                emit("error", text="Malformed app request.")
    finally:
        session.cancel()
        session.disable_voice(notify=False)


if __name__ == "__main__":
    asyncio.run(main())
