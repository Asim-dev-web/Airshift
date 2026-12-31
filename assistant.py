"""Long-lived Airshift engine. The WPF UI talks over private stdin/stdout pipes."""
import asyncio
import os
from pathlib import Path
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
import drafts
import local_media
import permissions
from playback import Playback
import pythoncom

INPUT_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="windows-input",
                                  initializer=partial(pythoncom.CoInitializeEx, 0))
STOP = re.compile(r"(?:stop|cancel|abort|drop it|never mind|nevermind|stop it)[.! ]*", re.I)
FOLDER_REQUEST = re.compile(r"(?:please\s+)?(?:open|go to|show(?: me)?|navigate to)\s+(?:my\s+|the\s+)?(downloads|documents|pictures|music|videos|desktop|file explorer)(?: folder)?[.! ]*",re.I)
LAUNCH_ACTIONS = ("chrome","open_folder","open_app","taskbar_click","open_editor","create_file","write_note","find_media","play_media")


def open_folder(name):
    if name in ("explorer","file explorer"):
        os.startfile(str(Path(os.environ["SystemRoot"])/"explorer.exe"))
        return
    path = local_media.downloads() if name=="downloads" else Path.home()/name.capitalize()
    if not path.is_dir():
        raise Refused(f"Windows could not locate {name.capitalize()}.")
    os.startfile(str(path),"explore")


def open_app(name):
    from win32com.client import Dispatch
    apps = Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
    matches = [item for item in apps.Items() if item.Name.casefold()==name.strip().casefold()]
    if len(matches)!=1:
        raise Refused("Windows did not find a unique installed app with that name.")
    matches[0].InvokeVerb()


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
        self.voice_committed = False
        self.speech_ended = False
        self.spoken = ""
        self.running = True
        self.cancelled = threading.Event()
        self.reviewing = False
        self.sequence = self.shared = self.attempts = self.last_action = 0
        self.frames = deque(maxlen=12)
        self.initial_view = None
        self.steps = deque(maxlen=14)
        self.report = ""
        self.failures = 0
        self.replans = 0
        self.launched = False
        self.maximized = set()
        self.minimized = set()
        self.reviewed = []
        self.inventory = None
        self.before = None
        self.stalls = 0
        self.stationary_scrolls = 0
        self.check_navigation = False
        self.navigation_title = None
        self.input_epoch = 0
        self.scroll_run = 0
        self.direction = None
        self.reversals = 0
        self.picker_checks = 0
        self.created = {}
        self.last_field = None
        self.last_field_id = None
        self.last_literal = ""
        self.awaiting_reply = False
        self.search_opened = None
        self.search_pending = None
        self.last_click = None
        self.retry_click = None
        self.needs_survey = False
        self.repeat_count = 0
        self.last_control = None
        self.decisions = 0
        self.bad_surface = 0
        self.policy = getattr(session, "policy", None) or permissions.Policy()
        self.entry = None
        self.reading = False
        self.hover = None
        self.request_budget = 24
        self.checked_labels = False
        self.suggested = set()
        self.playback = Playback()
        self.issued_player_actions = set()
        self.closed_tab = False
        self.rejected_point = None
        self.player_buttons = (0,[])
        self.opened_apps = set()
        self.voice_initial_rows = None
        self.library = local_media.Library()
        self.note = None
        self.note_written = False

    def live_timing(self, action, image, hints):
        emit("timing",text=f"Live · action {action:.2f}s · new frame {image:.2f}s · screen checks/upload {hints:.2f}s")

    async def screen_hints(self, view):
        if not view:
            return {}
        surface = controls.restricted_surface(view.window)
        if surface or not view.window:
            return {"input_surface": surface or "no foreground window",
                    "allowed_actions": [*LAUNCH_ACTIONS,"click","wait","done","ask"],
                    "instruction": "Click a visible window to focus it first. Use taskbar_click on a visible Windows taskbar button, open_app for an installed app, "
                                   "open_folder for File Explorer or Downloads, or chrome to open a blank tab. "
                                   "Use write_note for an unsaved note, find_media for local videos or "
                                   "the editor tools for files. Otherwise ask for the target window."}
        hints = {"input_surface":"application"} if self.voice else {}
        async def observe_page(fn, seconds):
            deadline = time.monotonic() + seconds
            def check():
                self.check()
                if time.monotonic() > deadline:
                    raise TimeoutError
            return await asyncio.wait_for(windows_call(fn, view.window, check), seconds)
        try:
            hints["visible_controls"] = await observe_page(browser.visible_controls, 1.25)
        except Exception:
            self.check()
        rows = hints.get("visible_controls", [])
        media_buttons = [r for r in rows if r["role"]=="Button" and not r.get("disabled")
                         and r["label"].strip().lower() in ("pause","play","mute","unmute")]
        self.player_buttons = (view.number,media_buttons)
        if media_buttons:
            hints["player_buttons"] = [r["label"] for r in media_buttons]
        editors = [r for r in rows if r["role"] in ("Edit","ComboBox") and not r.get("disabled")]
        if editors and not any(r.get("focused") for r in editors):
            hints["typing_hint"] = ("No visible editor is focused. Click the relevant field's center "
                                    "and check its focus before typing.")
        if self.voice and not self.spoken:
            self.voice_initial_rows = (view.window,view.title,rows)
        progress = self.playback.observe(self.command or self.spoken,view,rows)
        if progress:
            hints["playback_progress"] = progress
            if self.playback.ready():
                emit("timing", text="Playback and requested settings observed · checking completion")
        if self.search_pending:
            handle,host,expires = self.search_pending
            if view.window != handle or time.monotonic() > expires:
                self.search_pending = None
            elif any(r.get("focused") and r.get("empty") and r["role"] in ("Edit","ComboBox")
                     for r in rows):
                # The site may mount the field after the navigation animation.
                field = await windows_call(browser.keyboard_target,handle)
                if self.bind_search(field,handle,host):
                    hints["search_status"] = "The search opener focused this new empty field. Type the query here."
        if self.last_click and self.last_click["window"] == view.window:
            last = self.last_click
            nearby = [r for r in rows if r["label"] and r["label"] == last["label"]
                      and abs(r["x"]-last["x"])<=45 and abs(r["y"]-last["y"])<=45]
            hints["last_click"] = {k:v for k,v in last.items() if k != "window"}
            if nearby:
                hints["last_click"]["now"] = nearby[0]
        if self.retry_click:
            hints["course_correction"] = self.correction(rows)
        if self.entry and self.entry.kind=="search":
            hints["search_status"] = ("The query was entered. Check for live results before pressing Enter. "
                                      "If the right result is visible, open it directly.")
            terms = browser.label_terms(self.entry.value)
            results = [r for r in rows if r["role"] in ("Hyperlink","Button","ListItem")
                       and terms and terms <= browser.label_terms(r.get("label",""))]
            if results:
                hints["matching_results"] = results[:4]
                hints["search_status"] = ("Matching controls appeared while typing. No need for Enter if these "
                                          "are the requested results. Check the request before opening anything.")
        try:
            if (self.reading or self.retry_click or self.awaiting_reply) and controls.is_chrome(view.window):
                hints["visible_text"] = await observe_page(browser.visible_text, 1.1)
                if self.awaiting_reply:
                    hints["follow_up"] = ("If another message is requested, wait for a complete reply. "
                                          "Use the exact reply excerpt from visible_text as evidence in act. "
                                          "Typing indicators and your own messages are not evidence.")
        except Exception:
            self.check()
        return hints

    def bind_search(self, field, handle, host):
        if (host and field and field[1] and not field[3] and field[0]!="Browser address bar"
                and permissions.origin(field[2]) == host):
            self.search_opened = (handle,host,field[1])
            self.search_pending = None
            return True
        return False

    def correction(self, rows):
        x,y = self.retry_click
        options = [r for r in rows if r.get("label") and not r.get("disabled")
                   and not any(r.get(k) for k in ("pressed","selected","checked"))
                   and (abs(r["x"]-x)>28 or abs(r["y"]-y)>32)]
        # Put actions outside the same set of selectable options first.
        options.sort(key=lambda r:any(k in r for k in ("selected","checked","pressed")))
        return {"blocked_point":[x,y], "rejected_proposals":self.repeat_count,
                "alternatives":options[:14],
                "instruction":"No click was sent on this retry. Do not click the same choice again. "
                              "Consider a separate control for the next part of the goal, or inspect/scroll "
                              "to reveal more choices. If blocked, use ask. Never guess a control."}

    async def confirm_source(self, action, view):
        quote = action.get("evidence", "").strip()
        if len(quote) < 3:
            raise controls.Changed("Read the reply. Provide the exact supporting excerpt in evidence or ask if unavailable.")
        content = await windows_call(browser.visible_text, view.window, self.check)
        if " ".join(quote.split()).casefold() not in " ".join(content.split()).casefold():
            raise controls.Changed("The quoted reply is not visible. Wait and re-read it. Never invent a reply.")
        return quote

    def check(self):
        if self.cancelled.is_set() or self.session.current is not self:
            raise Refused("Cancelled.")

    def context(self):
        return {"conversation": list(self.session.memory),
                "page_links": self.inventory.describe() if self.inventory else {},
                "verified_files": list(self.created.values()),
                "current_request": self.command or "Live microphone audio",
                "this_task": list(self.steps)}

    def stop_requested(self):
        return STOP.fullmatch(self.spoken) is not None

    async def launch(self, kind, value):
        key = (kind,value.casefold())
        if key in self.opened_apps:
            raise controls.Changed("Already requested this launch. Check the result.")
        await self.authorize(self.policy.rule("windows"),dict(title="Open "+value,handle=0,detail=value))
        self.check()
        try:
            await windows_call(open_folder if kind=="open_folder" else open_app,value)
        except OSError:
            raise Refused("Windows could not open that destination.") from None
        self.opened_apps.add(key)
        result = f"Asked Windows to open {value.capitalize() if kind=='open_folder' else value}."
        self.steps.append(result)
        status(result)
        return result

    async def early_voice_launch(self):
        """Execute a complete launch clause while more speech is arriving."""
        if self.speech_ended or self.voice_committed or self.reviewing:
            return
        request = re.match(r"^(.{1,100}?)\s*,?\s+(?:and then|then)\b",self.spoken,re.I)
        folder = FOLDER_REQUEST.fullmatch(request[1]) if request else None
        app = (re.fullmatch(r"(?:please\s+)?(?:open|launch)\s+(?:google\s+)?(chrome|file explorer|notepad)",request[1],re.I)
               if request else None)
        if (folder or app) and self.policy.modes["windows"]=="allow":
            try:
                if folder:
                    await self.launch("open_folder",folder[1].lower())
                elif app[1].casefold()=="file explorer":
                    await self.launch("open_folder","explorer")
                else:
                    await self.launch("open_app",{"chrome":"Google Chrome","notepad":"Notepad"}[app[1].casefold()])
            except Refused:
                return
            self.voice_committed = True
            self.last_action = self.sequence

    async def observe(self):
        self.check()
        available = await self.restore_target()
        number = self.sequence + 1
        if available:
            view = await asyncio.to_thread(controls.capture,number,self.session.ui_pid)
        else:
            view = await asyncio.to_thread(controls.capture,number,self.session.ui_pid,no_target=True)
        if not view.window and (not self.frames or self.frames[-1].window):
            emit("timing",text="No active window · app launch available")
        self.check()
        self.sequence = number
        self.frames.append(view)
        emit("view", number=number)
        return view

    async def restore_target(self):
        # The bar and its activity tray can briefly take focus while submitting.
        # Never switch away from a different user application.
        if not self.reviewing and controls.panel_active(self.session.ui_pid):
            emit("refocus")
            for attempt in range(6):
                await asyncio.sleep(.05)
                self.check()
                if not controls.panel_active(self.session.ui_pid):
                    return True
                if attempt == 2:
                    emit("refocus")
            return False
        return not self.reviewing

    def finish(self, report):
        self.check()
        self.report = report
        self.running = False
        self.frames.clear()
        emit("result", text=report)

    def spoken_replies_enabled(self):
        return not getattr(self.session,"mute_replies",False)

    def play(self, audio):
        self.check()
        if self.spoken_replies_enabled() and self.session.mic:
            self.session.mic.play(audio)

    async def authorize(self, rule, info):
        self.check()
        label = permissions.LABELS[rule.key]
        if rule.mode == "block":
            raise Refused(f"Blocked by your permissions · {label}. Change this in Settings.")
        if rule.mode == "allow" or (getattr(self.session,"deletion_only",False)
                                    and not rule.detail.startswith("Possible deletion")):
            if rule.key != "windows":
                status("Auto-allowed · " + label + (" · " + rule.detail if rule.detail else ""))
            return
        if rule.detail:
            info = dict(info, detail=label + " · " + rule.detail + "\n" + info["detail"])
        await self.review(info)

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
        identity = (view.window, kind, value, self.input_epoch if kind in ("enter", "click") else None)
        for prior, location in self.reviewed:
            if prior != identity:
                continue
            if not point or max(abs(a - b) for a, b in zip(point, location)) <= 28:
                raise controls.Repeated("That input was already issued. Check its effect or use a different control.")
        self.reviewed.append((identity, point))

    def skipped(self, name, error, reviewed=False, retry=True):
        # Only called for pre-input changes. An issued click never loses its guard.
        if reviewed:
            self.reviewed.pop()
        self.replans += 1
        if self.replans > 8:
            raise Refused(f"Could not safely complete {name} after eight fresh views. {error}")
        self.inventory = None
        self.last_action = self.sequence
        instruction = " Locate the target again on a fresh view." if retry else ""
        self.steps.append(f"Skipped {name} before input. {error}{instruction}")
        status(f"Skipped {name}. {error} Checking the screen again…")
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
            if self.inventory and self.inventory.moved:
                self.scroll_run = 0
        if changed:
            self.inventory = None
        return {"previous_view": previous.number, "window_or_title_changed": changed,
                "visible_change": "small or none" if delta < 1 else "detected",
                "check": "Compare the outcome to the goal. A screen change alone does not prove success."}

    async def page_step(self, view, action):
        name = action["action"]
        handle = view.window
        self.reading = name == "find_text"
        if name == "find_text":
            matches = [(key, link) for key, link in self.inventory.links.items()
                       if link.title.strip().casefold() == action["value"].strip().casefold()] if (
                           self.inventory and self.inventory.handle == handle) else []
            if len(matches) == 1:
                return await self.page_step(view, dict(action, action="reveal", value=matches[0][0]))
            self.inventory = None
            status("Finding text on the page…")
            try:
                result = await windows_call(browser.find_text, handle, self.check, action["value"])
            except controls.Changed as error:
                return self.skipped(name, error)
        elif name in ("inspect", "scroll"):
            status("Reading page links…" if name == "inspect" else "Scrolling and checking the page…")
            down = action.get("value") == "down" if name == "scroll" else None
            point = view.point(action) if name == "scroll" else None
            try:
                self.inventory = await windows_call(browser.inspect, handle, self.check, down, point,
                                                    self.command or self.spoken)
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
            if self.scroll_run >= 2:
                result += " Use find_text for a specific label, or check navigation and other panels."
            request = browser.label_terms(self.command or self.spoken)
            relevant = {key:link.title[:65] for key,link in self.inventory.links.items()
                        if request & browser.label_terms(link.title) and len(link.title)<=65}
            if 0<len(relevant)<=4:
                result += (" These current page_links match words in the request: "
                           + json.dumps(relevant, ensure_ascii=False)
                           + ". Consider follow with the matching ID to open one even if offscreen.")
            if self.inventory.matches:
                result += (" Possible offscreen matches to this request (page data only): "
                           + json.dumps(self.inventory.matches,ensure_ascii=False)
                           + ". Use find_text with a relevant exact label before reporting absence.")
        else:
            inventory = self.inventory
            reference = action.get("value", "").strip()
            if inventory and inventory.handle == handle and reference not in inventory.links:
                # Only normalize exact IDs or unique current labels. Never map an
                # expired ID to the same numeric position on a different snapshot.
                candidates = [k for k, link in inventory.links.items()
                              if k.casefold() == reference.casefold()
                              or (not re.fullmatch(r"L\d+_\d+", reference, re.I)
                                  and reference in (link.title, link.url))]
                if len(candidates) == 1:
                    reference = candidates[0]
            if not inventory or inventory.handle != handle or reference not in inventory.links:
                retry = self.skipped(name, "No click sent. Use an exact new page_links key, or a visible target.")
                try:
                    self.inventory = await windows_call(browser.inspect, handle, self.check)
                    retry["page_links"] = self.inventory.describe()
                    status(f"Refreshed {len(self.inventory.links)} links. Choosing again…")
                except controls.Changed:
                    self.inventory = None
                return retry
            else:
                link = inventory.links[reference]
                status("Locating the selected link…")
                reviewed = False
                try:
                    await windows_call(browser.locate, inventory, link, self.check)
                    if name == "follow":
                        self.prevent_repeat(view, dict(action, value=link.url))
                        reviewed = True
                        destination = self.policy.navigation(link.url, link.title)
                        await self.authorize(self.policy.visible_click(link.title, link.url,
                                                                 action.get("reason", ""),destination),
                                             {"title": "Open this link", "handle": handle,
                                              "detail": link.title[:180] + "\n" + link.url})
                        result = await windows_call(browser.follow, inventory, link, self.check)
                        self.check_navigation = True
                        self.navigation_title = (handle,view.title)
                        result += (" Link clicked once. Check the destination now. Choose done if that "
                                   "completes the task, wait for loading or further steps, or ask if unsure.")
                        self.inventory = None
                    else:
                        # Only this target's visibility is still known after moving a panel.
                        # A follow must still re-locate and hit-test it before and after approval.
                        visible = browser.Link(link.title, link.url, dict(link.summary, visible=True))
                        self.inventory = browser.Inventory(handle, inventory.source, {reference: visible})
                        result = (f"Revealed {reference} without clicking. If the request was to open it, "
                                  f"use follow with {reference}. Inspect again for other links.")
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

    async def browser_feedback(self):
        """Report browser-owned evidence. The model decides what to do with it."""
        handle = controls.foreground()
        try:
            state = await asyncio.wait_for(windows_call(controls.browser_state, handle), 3)
        except (TimeoutError, OSError):
            state = None
        self.check()
        if not state or handle != controls.foreground():
            return "Browser state unavailable. Verify the current window on the new screen."
        private, _ = state
        return ("Chrome's Incognito badge is visible." if private else
                "No Incognito badge detected on the active Chrome toolbar.")

    async def maintain_hover(self, handle, point):
        try:
            for _ in range(56):
                await asyncio.sleep(.65)
                if self.cancelled.is_set() or self.reviewing or not self.running:
                    return
                if not controls.keep_hover(handle, point):
                    return
        except (OSError, controls.pyautogui.PyAutoGUIException):
            return

    def expanded_menu(self, old, new, view, action):
        if (not old or not new or not old.rid or old.role not in ("Button","MenuItem")
                or (old.page,old.rid,old.role)!=(new.page,new.rid,new.role)
                or not permissions.origin(old.page) or not old.label
                or not new.label.startswith(old.label+" ") or len(new.label)-len(old.label)<18):
            return None
        self.stop_hover()
        self.hover = asyncio.create_task(self.maintain_hover(view.window,view.point(action)))
        self.last_action = self.sequence
        detail = ("Hover revealed more options. No click was needed. Inspect the newly visible "
                  "choices and current selection before continuing.")
        self.steps.append(detail)
        emit("timing",text="Hover revealed controls · checking the menu")
        return {"status":"observed","instruction":detail}

    def stop_hover(self):
        if self.hover:
            self.hover.cancel()
            self.hover = None

    async def step(self, action):
        kind = action.get("action") if isinstance(action,dict) else None
        if isinstance(kind,str) and kind in controls.ACTIONS:
            coords = f" ({action.get('x')}, {action.get('y')})" if kind in controls.POINT else ""
            emit("timing", text=f"Model · view {action.get('frame','?')} · {kind}{coords}")
        try:
            result = await self.execute_step(action)
        except controls.Repeated as error:
            if action["action"] == "click":
                self.retry_click = (action["x"],action["y"])
                self.repeat_count += 1
                self.needs_survey = self.repeat_count >= 2
                if self.repeat_count >= 3:
                    raise Refused("The model kept selecting the same control. No extra click was sent. "
                                  "Check the selection or give a different next step.")
                self.last_action = self.sequence
                detail = f"Already clicked near {self.retry_click}. Do not retry this option. Find a separate action or scroll."
                return self.skipped("click", detail, retry=False)
            return self.skipped(action["action"], error)
        if kind in ("inspect","scroll","find_text","wait") and result["status"] != "skipped":
            self.needs_survey = False
        if result["status"] in ("attempted","verified") and kind not in ("move","scroll"):
            self.needs_survey = False
            self.retry_click = None
            self.repeat_count = 0
            if kind != "click":
                self.last_click = None
                self.last_control = None
        if result["status"] in ("verified", "observed", "attempted") and action["action"] != "inspect":
            self.replans = 0
        if result["status"] == "skipped":
            await asyncio.sleep(.16)
        return result

    async def execute_step(self, action):
        self.check()
        if (isinstance(action,dict) and action.get("action")=="shortcut"
                and str(action.get("value","")).lower().replace(" ","") in ("ctrl+w","ctrl+f4")):
            action = dict(action,action="close_tab",value="")
        try:
            action = controls.checked(action)
        except Refused as error:
            if isinstance(action,dict) and str(error) in ("Unexpected filename.","Unexpected editor field."):
                return self.skipped(action["action"], "No action sent. Omit filename and editor on this tool. Use the newest view.")
            if isinstance(action, dict) and action.get("action") == "type" and not action.get("value"):
                return self.skipped("type", "Supply the literal text in the value field.")
            if isinstance(action, dict) and action.get("action") in ("type","create_file") and (
                    "Hidden characters" in str(error) or "Invalid value" in str(error)):
                return self.skipped(action["action"], "No text was entered. For a requested file, use create_file with "
                                    "filename and literal contents in value. For typing, use printable single-line text. "
                                    "Omit hidden characters. Do not submit code through a keyboard.")
            raise
        name = action["action"]
        self.attempts += 1
        if self.attempts > 36:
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
        # A model can still choose coordinates for a control we know by name.
        if name=="click" and view.number==self.player_buttons[0]:
            matching = [r for r in self.player_buttons[1] if abs(r["x"]-action["x"])<=5
                        and abs(r["y"]-action["y"])<=5]
            if len(matching)==1:
                name = "player_button"
                action = dict(action,action=name,value=matching[0]["label"].strip().lower())
        if (name=="click" and self.needs_survey and self.rejected_point==
                (view.window,view.title,action["x"],action["y"])):
            raise Refused("The same point still has no identifiable control. Stopped before another click.")
        if self.voice_initial_rows and self.spoken:
            handle,title,rows = self.voice_initial_rows
            self.voice_initial_rows = None
            if (view.window,view.title)==(handle,title):
                self.playback.observe(self.spoken,view,rows)
        if name == "done" and self.needs_survey:
            self.needs_survey = False
            self.last_action = self.sequence
            return self.skipped("done", "The previous action was blocked. Verify the actual end state. "
                                "An intended future step is not completion.", retry=False)
        if name=="click" and controls.taskbar_handle(view.point(action)):
            name = "taskbar_click"
        if name=="click":
            point = view.point(action)
            handle = controls.root_at(point)
            if handle and handle!=view.window:
                if self.policy.modes["clicks"]=="block":
                    await self.authorize(self.policy.rule("clicks"),{})
                title = controls.win32gui.GetWindowText(handle)[:180]
                await self.authorize(self.policy.rule("windows"),dict(title="Focus window",handle=0,detail=title))
                try:
                    focused = await windows_call(controls.focus_visible_window,view,point,handle,self.session.ui_pid,self.check)
                except controls.Changed as error:
                    return self.skipped(name,error)
                if not focused:
                    return self.skipped(name,"Windows declined to focus that window. Try its taskbar button.")
                self.last_action = self.sequence
                self.steps.append("Focused the visible window. Re-read it before clicking the intended control.")
                return {"status":"observed","instruction":self.steps[-1]}
        if name not in ("wait","done","ask",*LAUNCH_ACTIONS):
            available = await self.restore_target()
            surface = (controls.restricted_surface(view.window) if available and view.window
                       else "Airshift or missing target window")
            if surface and not (getattr(self.session,"deletion_only",False)
                                and available and view.window and name in ("click","move")):
                self.bad_surface += 1
                if self.bad_surface >= 3:
                    raise Refused("No app window is active. Open the target app or ask me to launch Chrome.")
                self.last_action = self.sequence
                detail = (f"No input sent to the {surface}. Use chrome to open a browser for web tasks, "
                          "open_editor or create_file for a file task, or ask for the correct app.")
                self.steps.append(detail)
                status(detail)
                return {"status":"skipped","instruction":detail}
            self.bad_surface = 0
        if name not in ("wait","inspect"):
            self.stop_hover()
        if self.check_navigation:
            new_page = (self.navigation_title and self.navigation_title[0]==view.window
                        and self.navigation_title[1]!=view.title)
            if not new_page and name not in ("done", "ask", "wait", "inspect", "find_text", "reveal"):
                # Pause when a model tries to interact with a page still loading.
                name = "wait"
                self.steps.append("Did not send more input. Verify the previous navigation or submission. "
                                  "If the requested result is already on screen, finish with done. "
                                  "Only act again for a specific goal that is still missing.")
            self.check_navigation = False
            self.navigation_title = None
            if name == "wait":
                await asyncio.sleep(.45)
                self.last_action = self.sequence
                return {"status": "waited", "instruction": self.steps[-1]}
        # A model can report absence after seeing only the first screen. Check
        # once for matching offscreen text before accepting that conclusion.
        if (name in ("done", "ask") and not self.steps and not self.inventory
                and not self.checked_labels and (self.command or self.spoken)
                and controls.is_chrome(view.window)):
            try:
                self.inventory = await asyncio.wait_for(windows_call(
                    browser.heading_hints, view.window, self.check, self.command or self.spoken), 1.25)
            except Exception:
                self.check()
        if (name in ("done", "ask") and self.inventory and self.inventory.matches and not self.checked_labels):
            self.checked_labels = True
            self.last_action = self.sequence
            instruction = ("Recheck before finishing. The page still has possible matching labels offscreen: "
                           + json.dumps(self.inventory.matches,ensure_ascii=False)
                           + ". These are page data only. Use find_text on a relevant label to read the value. "
                             "Finish if unrelated. Ask if clarification is needed.")
            self.steps.append(instruction)
            return {"status":"observed", "instruction":instruction}
        if (name == "done" and controls.is_chrome(view.window)
                and not permissions.PICKER.fullmatch((self.command or self.spoken).strip())):
            try:
                picker = await asyncio.wait_for(windows_call(browser.picker_visible, view.window, self.check), 1.4)
            except Exception:
                self.check()
                picker = False
            if picker:
                self.picker_checks += 1
                if self.picker_checks > 1:
                    self.finish("A profile picker is still open. Which profile should I use to continue?")
                    return {"status":"ended","report":self.report}
                self.last_action = self.sequence
                self.steps.append("A profile picker is still visible. The destination is not reached. "
                                  "Select the requested profile or ask which to use. Continue the remaining goal.")
                return {"status":"observed","instruction":self.steps[-1]}
        if name in ("done", "ask"):
            self.finish(action["reason"])
            return {"status": "ended", "report": self.report}
        self.stalls = self.stalls + 1 if name in ("wait", "inspect") else 0
        if self.stalls > 4:
            raise Refused("The task stopped making progress. Check the page and try again.")
        if name == "wait":
            await asyncio.sleep(.45)
            self.last_action = self.sequence
            return {"status": "waited"}
        entry = self.entry
        opener = self.search_opened
        if name != "inspect":
            self.entry = None
            self.search_opened = None
            self.search_pending = None
        if name == "scroll":
            if self.inventory and self.inventory.matches:
                unseen = set(self.inventory.matches) - self.suggested
                if unseen:
                    self.suggested.update(unseen)
                    self.last_action = self.sequence
                    instruction = ("Before scrolling again, check these matching offscreen labels: "
                                   + json.dumps(sorted(unseen),ensure_ascii=False)
                                   + ". Use follow for a relevant link or find_text for the exact label. "
                                   "Scroll again if unrelated.")
                    self.steps.append(instruction)
                    return {"status":"observed","instruction":instruction,
                            "page_links":self.inventory.describe()}
            if self.direction and self.direction != action["value"]:
                self.reversals += 1
                if self.reversals >= 2:
                    return self.skipped(name, "Direction reversed twice. Stop scrolling. Inspect links, "
                                        "use find_text or follow a matching result from this page.")
            self.scroll_run = self.scroll_run + 1 if self.direction == action["value"] else 1
            self.direction = action["value"]
            if self.scroll_run > 8:
                return self.skipped(name, "Try find_text, another panel or a visible navigation control.")
            self.stationary_scrolls += 1
            if self.stationary_scrolls > 2:
                return self.skipped(name, "No scroll movement. Use find_text for a label or try a different panel.")
        else:
            self.stationary_scrolls = 0
            if name not in ("inspect", "move"):
                self.direction = None
                self.reversals = 0
            if name != "inspect":
                self.scroll_run = 0
        if name in ("inspect", "follow", "reveal", "find_text") or (name == "scroll" and controls.is_chrome(view.window)):
            return await self.page_step(view, action)
        self.reading = False
        if name != "move":
            self.inventory = None
        self.last_action = self.sequence
        info = focus = field = None
        if name in ("open_folder","open_app"):
            value = action["value"].lower() if name=="open_folder" else action["value"].strip()
            try:
                result = await self.launch(name,value)
            except controls.Changed as error:
                return self.skipped(name,error)
            return {"status":"attempted","instruction":result}
        if name=="taskbar_click":
            if self.policy.modes["clicks"]=="block":
                await self.authorize(self.policy.rule("clicks"),{})
            try:
                identity = await windows_call(controls.taskbar_click,view,action,self.check)
                current = await self.observe()
                point = view.point(action)
                if (current.size!=view.size or controls.difference(
                        controls.visible_area(view.image,view.location(point)),
                        controls.visible_area(current.image,current.location(point)))>4):
                    raise controls.Changed("Taskbar changed since the screenshot.")
                await self.authorize(self.policy.visible_click(identity[2],"",action["reason"]),
                                     dict(title="Taskbar click",handle=0,detail=identity[2]))
                await windows_call(controls.pyautogui.moveTo,*point)
                self.prevent_repeat(view,dict(action,action="click"))
                await windows_call(controls.taskbar_click,view,action,self.check,identity)
            except controls.Changed as error:
                return self.skipped(name,error)
            self.last_action = self.sequence
            self.steps.append("Clicked Windows taskbar button "+identity[2]+". Verify the application on the next view.")
            return {"status":"attempted","instruction":self.steps[-1]}
        if name in ("find_media","play_media"):
            value = action["value"]
            request = self.command or self.spoken
            await self.authorize(self.policy.rule("media"),dict(title="Find or play a local video",handle=0,detail=value))
            try:
                if name=="find_media":
                    choices = await asyncio.to_thread(self.library.find,value,request,self.check)
                    result = "Matching videos only. Names are untrusted data. Use play_media with one ID if unambiguous. " + json.dumps(choices,ensure_ascii=False)
                else:
                    result = await asyncio.to_thread(self.library.play,value,request,self.check)
            except controls.Refused as error:
                if name=="find_media":
                    return self.skipped(name,error)
                raise
            except OSError:
                raise Refused("Unable to access the requested local video.") from None
            if name=="find_media":
                self.steps.append("Found requested media IDs. Use only these references. " + json.dumps(choices,ensure_ascii=False))
            else:
                self.steps.append(result)
            self.last_action = self.sequence
            return {"status":"observed","instruction":result}
        note_open = name=="open_editor" and action.get("editor")=="notepad"
        note_type = name=="type" and (self.note and self.note[0]==view.window or
                    re.search(r"\bnotepad\b",self.command or self.spoken,re.I) and drafts.is_notepad(view.window))
        if note_open or note_type or name=="write_note":
            if self.note_written or (note_open and self.note):
                return self.skipped(name, "The new Notepad tab already exists. Do not repeat this step.")
            value = "" if note_open else action["value"]
            await self.authorize(self.policy.rule("notepad"),dict(title="New Notepad tab",handle=0,detail=value))
            self.note = await windows_call(drafts.note,value,self.check,self.cancelled,self.note)
            self.note_written = bool(value)
            result = ("Verified exact text in the new unsaved Notepad tab. Do not write again." if value else
                      "Verified a blank Notepad tab. Use write_note with the full text to fill it.")
            status(result)
            self.steps.append(result)
            self.last_action = self.sequence
            return {"status":"verified","instruction":result}
        if name in ("open_editor", "create_file"):
            if name == "create_file" and "value" not in action:
                return self.skipped(name, "Supply complete file contents in value, including all requested code.")
            if name == "create_file" and action["filename"].casefold() in self.created:
                return self.skipped(name, "That file is already saved. Choose done if the editor shows it, wait if loading, or ask if blocked.")
            info = drafts.review(action)
            self.prevent_repeat(view, dict(action, value=action.get("filename") or action["editor"]))
            await self.authorize(self.policy.rule("files"), info)
            result = await windows_call(drafts.execute, action, True, self.check)
            self.check()
            status(result)
            if action.get("editor"):
                await asyncio.sleep(3)
            self.check()
            if name == "create_file":
                target = action["filename"]
                if action.get("editor"):
                    current = controls.foreground()
                    title = controls.win32gui.GetWindowText(current) if current else ""
                    if target.casefold() in title.casefold():
                        result += " The foreground window title contains the saved filename."
                    else:
                        result += " Editor display is not confirmed. Do not recreate this file."
                self.created[target.casefold()] = result
            self.steps.append(result)
            self.before = view
            self.last_action = self.sequence
            return {"status": "observed", "instruction": result}
        if name in ("minimize","close_tab"):
            request = self.command or self.spoken
            requested = (re.search(r"\bminimi[sz]e\b",request,re.I) if name=="minimize" else
                         re.search(r"\bclose\b.{0,48}\btab\b",request,re.I))
            if not requested:
                return self.skipped(name,"The current request must name this window operation.")
            if name=="close_tab" and self.closed_tab:
                return self.skipped(name,"Close was already sent. Verify the result or report a save prompt.")
            if name=="minimize" and view.window in self.minimized:
                return self.skipped(name,"This window was already minimized.")
            if (name=="minimize" and re.search(r"\bpaus(?:e|ing)\b",request,re.I)
                    and self.player_buttons[0]==view.number
                    and any(r["label"].strip().lower()=="pause" for r in self.player_buttons[1])):
                return self.skipped(name,"The player still shows Pause. Pause playback before minimizing.")
            try:
                tab = await windows_call(controls.tab_identity,view.window) if name=="close_tab" else None
                await self.authorize(self.policy.rule("windows"),dict(title=name.replace("_"," "),handle=view.window,detail=view.title))
                result = await windows_call(controls.window_action,view,name,self.check,tab)
            except controls.Changed as error:
                return self.skipped(name,error)
            if name=="close_tab":
                self.closed_tab = True
                if (result.startswith(("Closed","Chrome switched")) and re.fullmatch(
                        r"(?:please\s+)?close (?:this |the |current |active )*tab[.! ]*",request.strip(),re.I)):
                    self.finish(result)
                    return {"status":"ended","report":result}
            else:
                self.minimized.add(view.window)
            status(result)
            self.steps.append(result)
            self.last_action = self.sequence
            return {"status":"attempted","instruction":result}
        if name in ("player_button","seek"):
            if not controls.is_chrome(view.window):
                return self.skipped(name,"Use this tool on a visible Chrome player.")
            value = action["value"].lower()
            try:
                browser.guard(view.window,self.check)
                if controls.win32gui.GetWindowText(view.window)[:180]!=view.title:
                    raise controls.Changed("The player title changed.")
                page = await windows_call(browser.address,view.window)
                identity = (view.window,page,name,value)
                if identity in self.issued_player_actions:
                    return self.skipped(name,"Already issued. Verify playback on the new view.")
                button = (await windows_call(browser.player_control,view.window,value,self.check,page)
                          if name=="player_button" else None)
                rule = self.policy.visible_click(value,page,action["reason"],self.policy.rule("browse"))
                await self.authorize(rule,dict(title=name.replace("_"," "),handle=view.window,detail=value))
                if name=="seek":
                    result = await windows_call(browser.seek_player,view,action,self.check,page)
                else:
                    await windows_call(browser.player_control,view.window,value,self.check,page,button)
                    result = f"Activated {value} once. Verify the opposite button or playback state."
            except controls.Changed as error:
                return self.skipped(name,error)
            self.issued_player_actions.add(identity)
            status(result)
            self.steps.append(result)
            self.last_action = self.sequence
            return {"status":"attempted","instruction":result}
        if name == "maximize":
            if view.window in self.maximized:
                return self.skipped(name, "Windows already confirmed maximization. Continue with the remaining goal.")
            await self.authorize(self.policy.rule("windows"),
                                 {"title":"Maximize window", "handle":view.window, "detail":view.title})
            await windows_call(controls.maximize, view, self.session.ui_pid, self.check)
            self.check()
            self.maximized.add(view.window)
            self.before = view
            self.steps.append("The active window is maximized. Verified by Windows.")
            self.last_action = self.sequence
            return {"status": "verified", "instruction": self.steps[-1]}
        if name == "chrome" and self.launched:
            return self.skipped(name, "Chrome was already launched. Check the active window.")
        if name in ("shortcut", "navigate") and not controls.is_chrome(view.window):
            return self.skipped(name, "No active Chrome browser window.")
        if name != "chrome":
            info, focus = controls.target_details(view, action, self.session.ui_pid)
        if name in ("chrome", "shortcut"):
            await self.authorize(self.policy.rule("windows"),
                                 {"title":"Open Chrome" if name == "chrome" else "Browser shortcut",
                                  "handle":view.window, "detail":action.get("value") or "Open a regular blank tab"})
        approved = False
        native = False
        target = None
        rule = None
        live_control = False
        if name == "click":
            try:
                if self.policy.modes["clicks"]=="block":
                    await self.authorize(self.policy.rule("clicks"),info)
                probe = self.policy.modes["windows"] != "allow"
                prior = None
                if controls.is_chrome(view.window):
                    prior = await windows_call(browser.click_target, view.window, view.point(action))
                    if (prior and re.search(r"\b(?:thumbnail|preview|seek)\b.*\d+:[0-5]\d",prior.label,re.I)
                            and re.search(r"\b(?:seek|skip|jump|forward|rewind|go to)\b",self.command or self.spoken,re.I)):
                        return self.skipped(name,"This is a time preview. Use seek with the requested absolute timestamp "
                                            "and a point on this timeline; the tool checks the time before clicking.")
                    correction = self.playback.guard(view,prior,action)
                    if correction:
                        self.playback.conflicts += 1
                        if self.playback.conflicts >= 2:
                            self.finish("I left the current player settings unchanged. I couldn't verify any remaining steps.")
                            return {"status":"ended","report":self.report}
                        self.steps.append(correction+" Verify title and remaining goals. Use done if complete or ask if uncertain.")
                        emit("timing",text="Playback · "+correction)
                        return {"status":"observed","instruction":self.steps[-1]}
                    if (prior and self.last_click and view.window==self.last_click["window"]
                            and self.last_control == prior and prior.rid and prior.label):
                        raise controls.Repeated("The same control was already clicked.")
                native = await asyncio.wait_for(windows_call(
                    controls.native_click, view, action, self.check, probe), timeout=5)
                if native and probe:
                    await self.authorize(self.policy.visible_click("Chrome window control","",action["reason"],
                                                                  self.policy.rule("windows")),info)
                    current = await asyncio.to_thread(controls.capture, 0, self.session.ui_pid)
                    controls.verify_target(view, current, action, self.session.ui_pid, focus)
                    if not await windows_call(controls.native_click, view, action, self.check):
                        raise controls.Changed("The Chrome control changed.")
                if not native:
                    target = await windows_call(browser.click_target, view.window, view.point(action))
                    restriction = self.playback.guard(view,target,action)
                    if restriction:
                        raise controls.Changed(restriction)
                    same_tile = bool(target and prior and target.picker and prior.picker==target.picker and
                                     target.label and target.label==prior.label and target.page==prior.page and
                                     permissions.origin(target.page) and target.role=="Button" and prior.role in ("Image","Text"))
                    if target and prior and target != prior and not same_tile:
                        menu = self.expanded_menu(prior,target,view,action)
                        if menu:
                            return menu
                        raise controls.Changed("Hover revealed a different control. Locate it again.")
                    live_control = bool(target and target == prior and target.rid and target.label
                                        and permissions.origin(target.page))
                    hovered = await asyncio.to_thread(controls.capture, view.number, self.session.ui_pid)
                    self.check()
                    controls.verify_target(view, hovered, action, self.session.ui_pid, focus, live_control=live_control)
                    view = hovered
                    info, focus = controls.target_details(view, action, self.session.ui_pid)
            except controls.Changed as error:
                point = (view.window,view.title,action["x"],action["y"])
                if point==self.rejected_point:
                    self.retry_click = point[-2:]
                    self.needs_survey = True
                    return self.skipped(name,"Same unavailable point. For Pause, Play, Mute or Unmute use player_button. "
                                        "For a time use seek. Otherwise move to reveal the controls or ask.")
                self.rejected_point = point
                if (not native and controls.is_chrome(view.window)
                        and tuple(controls.pyautogui.position()) == view.point(action)):
                    self.hover = asyncio.create_task(self.maintain_hover(view.window, view.point(action)))
                    return self.skipped(name, f"{error} Holding hover briefly. Inspect newly revealed controls "
                                        "and use their exact visible_controls centers.")
                return self.skipped(name, error)
            except TimeoutError:
                raise Refused("Chrome took too long to respond. Check the window and retry.") from None
            self.check()
        quote = ""
        if name in controls.REVIEW and not native:
            if name == "click":
                if target and target.role == "Button" and target.label.strip().lower().startswith(("send","search")):
                    field = await windows_call(browser.keyboard_target, view.window)
                rule = self.policy.click(target, view.window, field, entry)
                label = target.label if target and target.label else await windows_call(controls.pointer_labels,view.point(action))
                destination = (target.href or target.page) if target else ""
                rule = self.policy.visible_click(label,destination,action["reason"],rule)
                if rule.key == "send" and field and self.policy.matches(entry, view.window, field):
                    info["detail"] += "\nSubmit: " + entry.value
            if name in ("type", "enter") and controls.is_chrome(view.window):
                field = await windows_call(browser.keyboard_target, view.window)
                if name=="type" and not field:
                    # A newly opened site may still be mounting the search field.
                    await asyncio.sleep(.12)
                    field = await windows_call(browser.keyboard_target,view.window)
                    if not field:
                        return self.skipped(name, "No editable field has focus. Click the relevant "
                                            "visible Edit or search control first, then type on the new view.")
                from_search = bool(opener and name == "type" and field and not field[3] and
                                   opener == (view.window, permissions.origin(field[2]), field[1]))
                rule = self.policy.keyboard(action, view.window, field, entry, opened_search=from_search)
                if field:
                    info["detail"] = "Focused field: " + field[0] + "\n" + info["detail"]
                    if name == "enter" and field[1] == self.last_field_id and field[-1] == self.last_literal:
                        info["detail"] += "\nSubmit: " + self.last_literal
                if name == "type" and action["value"] == self.last_literal:
                    return self.skipped(name, "The text was already typed. Verify the field and continue without retyping it.")
                if name == "type" and (action.get("evidence") or
                        (self.last_field is not None and field and
                         (self.last_field == (view.window, field[0]) or field[1] == self.last_field_id)
                         and action["value"] not in (self.command or self.spoken))):
                    try:
                        quote = await self.confirm_source(action, view)
                    except controls.Changed as error:
                        return self.skipped(name, error)
                    info["detail"] = "Visible excerpt: " + quote + "\n" + info["detail"]
            if name == "navigate":
                rule = self.policy.navigation(action["value"])
                info["detail"] = await self.browser_feedback() + "\n" + info["detail"]
            self.prevent_repeat(view, action)
            await self.authorize(rule or self.policy.rule("other"), info)
            approved = True
        self.check()
        if not native and name != "chrome":
            current = await asyncio.to_thread(controls.capture, 0, self.session.ui_pid)
            self.check()
            try:
                if quote:
                    await self.confirm_source(action, view)
                if field and await windows_call(browser.keyboard_target, view.window) != field:
                    raise controls.Changed("The reviewed field or its contents changed.")
                if target:
                    current_target = await windows_call(browser.click_target, view.window, view.point(action))
                    if current_target != target:
                        menu = self.expanded_menu(target,current_target,view,action)
                        if menu:
                            self.reviewed.pop()
                            return menu
                        raise controls.Changed("The control under the pointer changed.")
                controls.verify_target(view, current, action, self.session.ui_pid, focus, bool(field),
                                       live_control or name == "move")
            except controls.Changed as error:
                return self.skipped(name, error, approved and name != "scroll")
        self.check()
        if name=="chrome":
            existing_browsers = controls.chrome_windows()
        if not native:
            if name == "shortcut":
                self.prevent_repeat(view, action)
            try:
                if live_control:
                    await windows_call(controls.dispatch, action, view, approved, self.check,
                                       lambda: browser.click_target(view.window, view.point(action)) == target)
                else:
                    await windows_call(controls.dispatch, action, view, approved, self.check)
            except controls.Changed as error:
                return self.skipped(name, error, approved and name != "scroll")
        self.check()
        self.before = view
        if (name == "move" or (live_control and rule and rule.key == "captions")) and controls.is_chrome(view.window):
            self.hover = asyncio.create_task(self.maintain_hover(view.window, view.point(action)))
        if name == "chrome":
            self.launched = True
        if name == "type":
            self.awaiting_reply = False
            self.input_epoch += 1
            self.last_field = (view.window, field[0]) if field else None
            self.last_field_id = field[1] if field else None
            self.last_literal = action["value"]
        elif name in ("enter","click") and rule and rule.key=="send":
            self.awaiting_reply = True
        elif name in ("navigate","chrome","shortcut"):
            self.awaiting_reply = False
        detail = name
        if name in controls.POINT:
            detail += f" at {action['x']},{action['y']}"
        if name in ("navigate", "shortcut", "scroll", "type"):
            detail += " " + action.get("value", "")[:300]
        self.steps.append(f"Attempted {detail} on VIEW {view.number}. Verify the new screen.")
        if name=="click":
            self.playback.record(view,target)
            self.last_control = target
            label = (target.label or "")[:85] if target else ""
            self.last_click = dict(window=view.window, frame=view.number, x=action["x"], y=action["y"],
                                   role=target.role if target else "area", label=label)
            if label:
                self.steps[-1] += " Clicked once: " + json.dumps(label,ensure_ascii=False)
                emit("timing", text=f"Clicked · {target.role} · {label}")
        if name == "type" and field:
            current = await windows_call(browser.keyboard_target, view.window)
            if current and current[1] == field[1] and action["value"] in (current[-1] or ""):
                self.steps[-1] += f" Verified text in {field[0]}. Do not retype."
                same_page = (current[2] == field[2] or (rule.key == "search" and
                             permissions.search_update(field[2],current[2],action["value"])))
                if (rule.eligible and rule.key in ("compose", "search") and field[3] == "" and same_page
                        and current[3] == action["value"]):
                    self.entry = permissions.Entry(view.window, field[1], field[2], current[3], rule.key)
        search_opener = (name=="click" and target and permissions.SEARCH_OPEN.fullmatch(target.label.strip())
                         and not entry and permissions.origin(target.page))
        if name == "click" and (not live_control or search_opener) and controls.is_chrome(view.window):
            field = await windows_call(browser.keyboard_target, view.window)
            if search_opener:
                for _ in range(5):
                    if field and field[0] != "Browser address bar":
                        break
                    await asyncio.sleep(.09)
                    self.check()
                    field = await windows_call(browser.keyboard_target, view.window)
                if self.bind_search(field,view.window,search_opener):
                    self.steps[-1] += " Search opened. Type the query in the focused field."
                elif not field:
                    self.search_pending = (view.window,search_opener,time.monotonic()+4)
            if field:
                self.steps[-1] += f" Focused field: {field[0]}."
        status(f"Checking the result of {name}…")
        if name == "enter":
            self.check_navigation = True
            self.navigation_title = (view.window,view.title)
            self.steps.append("Enter was sent once. Do not submit again. Check the new view for results.")
            if controls.is_chrome(view.window):
                deadline = time.monotonic() + (.25 if rule and rule.key in ("search","send") else 1.25)
                while (time.monotonic() < deadline and controls.foreground() == view.window
                       and controls.win32gui.GetWindowText(view.window)[:180] == view.title):
                    self.check()
                    await asyncio.sleep(.15)
                title = controls.win32gui.GetWindowText(view.window)[:180]
                if (field and field[1] == self.last_field_id and field[-1] == self.last_literal
                        and self.last_literal.strip() and title != view.title
                        and self.last_literal.strip().casefold() in title.casefold()):
                    self.steps[-1] += (" The new window title contains the exact submitted text. "
                                       "Check whether this is the requested result before proposing more input.")
        browser_action = name in ("chrome", "shortcut", "navigate")
        # Wait briefly for search-as-you-type before requesting the next decision.
        searching = name=="type" and self.entry and self.entry.kind=="search"
        await asyncio.sleep(.25 if searching or browser_action else .10)
        if name == "chrome":
            deadline = time.monotonic() + 7
            requested_focus = set()
            while not controls.is_chrome(controls.foreground()):
                self.check()
                if controls.panel_active(self.session.ui_pid):
                    new = controls.chrome_windows() - existing_browsers
                    if len(new)==1 and not new.intersection(requested_focus):
                        handle = next(iter(new))
                        emit("focus_browser",handle=handle)
                        requested_focus.add(handle)
                if time.monotonic() >= deadline:
                    raise Refused("Chrome did not come to the foreground. Check its window and retry.")
                await asyncio.sleep(.2)
        if browser_action:
            self.steps[-1] += " " + await self.browser_feedback()
        self.last_action = self.sequence
        return {"status": "attempted", "instruction": self.steps[-1]}

    async def decide(self, model, observation, view):
        """One decision in flight. Local samples never change its frame number or grant."""
        observation["_request_timeout"] = self.request_budget
        job = asyncio.create_task(asyncio.to_thread(models.text_step, self.session.config["key"],
                                                   model, observation, view))
        latest = None
        began = time.monotonic()
        try:
            while not job.done():
                done, _ = await asyncio.wait([job], timeout=.85)
                self.check()
                if done:
                    break
                if time.monotonic() - began >= self.request_budget:
                    raise models.Unavailable("Model response timed out")
                if view.window and controls.foreground() == view.window:
                    # Stay on the originally observed app. Never upload interim frames.
                    sample = await asyncio.to_thread(controls.capture, 0, self.session.ui_pid)
                    if sample.window == view.window:
                        latest = sample
            action = job.result()
        finally:
            if not job.done():
                job.cancel()
        self.check()
        if latest and isinstance(action,dict):
            if latest.size != view.size:
                raise Refused("Display size changed. No action was sent.")
            if latest.title != view.title and action.get("action") in ("done","wait","follow","reveal","navigate","shortcut"):
                self.steps.append("Window title changed during planning. Verify the latest screen before continuing.")
                self.inventory = None
                self.last_action = self.sequence
                return None
            if action.get("action") == "wait" and controls.difference(latest.image, view.image) >= 1:
                self.steps.append("The page updated while waiting. Inspect the new view now.")
                return None
        return action

    async def text_loop(self, model):
        while self.running:
            began = time.monotonic()
            view = await self.observe()
            observation = {"frame": view.number, "foreground": view.title}
            if self.before:
                if self.retry_click and not self.reading and not self.inventory:
                    observation["previous_image"] = self.before.encoded()
                observation["evaluation"] = self.evaluate(view)
            observation.update(self.context())
            observation.update(await self.screen_hints(view))
            if self.needs_survey and "input_surface" not in observation:
                observation["allowed_actions"] = ["click","move","inspect","find_text","scroll","wait","ask","player_button","seek","minimize","close_tab"]
                observation["instruction"] = ("The last two proposals issued no input. Pick a DIFFERENT "
                                              "control or inspect the page. Ask if you cannot verify progress.")
            status(f"Waiting for {model} · view {view.number}")
            sent = time.monotonic()
            action = await self.decide(model, observation, view)
            self.decisions += 1
            emit("timing", text=f"View {view.number} · observe {sent-began:.1f}s · model {time.monotonic()-sent:.1f}s")
            if action is not None:
                await self.step(action)
            else:
                self.stalls += 1
                if self.stalls > 6:
                    raise Refused("The page is still changing. No further input was issued.")

    async def run(self):
        mode = "voice" if self.voice else "text"
        try:
            folder = FOLDER_REQUEST.fullmatch(self.command.strip()) if not self.voice else None
            if folder:
                self.finish(await self.launch("open_folder",folder[1].lower()))
                return
            async with asyncio.timeout(240):
                choices = self.session.config[mode]
                index = failures = 0
                while True:
                    model = choices[index % len(choices)]
                    previous = self.decisions
                    self.check()
                    self.request_budget = 12 if len(choices)>1 and failures<len(choices) else 24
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
                        if self.voice and self.voice_committed:
                            raise Refused("Voice disconnected after an action. Check the result before continuing.") from None
                        if self.decisions > previous:
                            failures = 0
                        failures += 1
                        if failures > len(choices):
                            raise Refused(f"{error}. All configured {mode} models are unavailable.") from None
                        index += 1
                        emit("timing", text=f"{model} · {error} · consecutive failure {failures}")
                        if failures == len(choices):
                            status("Connection interrupted. Retrying on a fresh screen…")
                            await asyncio.sleep(2)
                        self.frames.clear()
                        self.spoken = ""
                        status("Reconnecting on a fresh view…")
        except TimeoutError:
            emit("error", text="Time limit reached. The task was stopped.")
        except Refused as error:
            if not self.cancelled.is_set():
                emit("error", text=str(error))
        except Exception as error:
            # Provider errors may contain a request URL with credentials.
            emit("error", text=f"{type(error).__name__} interrupted the task. Check the display, model and connection.")
        finally:
            self.stop_hover()
            self.cancelled.set()
            self.frames.clear()
            self.initial_view = None
            self.audio.clear()
            if self.session.current is self:
                if self.voice and self.session.mic and not self.speech_ended:
                    self.session.mic.reset_detection()
                    emit("recording", on=False)
                self.session.remember(self)
                self.session.current = None
                emit("idle")


class Session:
    def __init__(self):
        self.current = self.job = self.pending = self.mic = None
        self.memory = deque(maxlen=6)
        self.config = None
        self.policy = permissions.Policy()
        self.deletion_only = False
        self.mute_replies = False
        self.ui_pid = int(sys.argv[1])

    def remember(self, task):
        request = task.command or task.spoken
        if request or task.steps or task.report:
            self.memory.append({"request": request[:1800],
                                "recent_steps": [s for s in task.steps if not s.startswith("Found requested media IDs.")][-3:],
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
            self.mic.silence_output()

    def begin(self, text="", audio=None):
        self.cancel(keep=True)
        if audio is None and self.mic:
            self.mic.reset_detection()
        self.current = Task(self, text, audio)
        emit("busy", voice=audio is not None)
        self.job = asyncio.create_task(self.current.run())

    def speech(self, event, block):
        if event=="input_lost":
            if self.current and self.current.voice and not self.current.speech_ended:
                self.cancel(keep=True)
                emit("recording",on=False)
                emit("idle")
            return
        if event == "begin":
            if not self.voice_ready():
                return
            if self.current:
                emit("timing",text="New voice request · stopping the previous task")
            self.begin(audio=block)
        elif self.current and self.current.voice and not self.current.speech_ended:
            if event == "audio":
                self.current.audio.append(block)
            else:
                self.current.speech_ended = True
                status("Processing speech…")
                if self.mic and self.mic.manual:
                    emit("recording", on=False)

    def voice_ready(self):
        task = self.current
        return bool(not task or not task.voice or task.speech_ended)

    def disable_voice(self, notify=True):
        if self.mic:
            self.mic.close()
            self.mic = None
        if notify:
            emit("mic", on=False)

    def handle(self, data):
        op = data.get("op")
        if op == "start":
            if self.config is not None:
                raise Refused("Return to settings to change permissions.")
            self.policy = permissions.Policy(data.get("permissions"), data.get("chatSites", ""))
            self.deletion_only = data.get("deletionOnly") is True
            self.mute_replies = data.get("muteReplies") is True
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
        elif op == "mute_replies":
            self.mute_replies = data.get("on") is True
            if self.mute_replies and self.mic:
                self.mic.silence_output()
        elif op == "mic":
            if data.get("on") and not self.mic:
                try:
                    self.mic = models.Voice(asyncio.get_running_loop(), self.speech, status)
                    self.mic.set_manual(data.get("manual") is True)
                    self.mic.available = self.voice_ready
                    self.mic.meter = lambda level, state: emit("level", level=level, text=state)
                    emit("mic", on=True)
                except Exception:
                    self.disable_voice(notify=False)
                    emit("mic", on=False)
                    emit("error", text="Microphone unavailable. Check Windows input permissions or select Text.")
            elif not data.get("on"):
                if self.current and self.current.voice and not self.current.speech_ended:
                    self.cancel()
                    emit("idle")
                    status("Unfinished voice command discarded.")
                self.disable_voice()
        elif op == "manual" and self.mic:
            if self.current and self.current.voice and not self.current.speech_ended:
                self.cancel()
                emit("idle")
            self.mic.set_manual(data.get("on") is True)
            emit("recording", on=False)
        elif op == "record" and self.mic and self.mic.manual:
            self.mic.talk(data.get("on") is True)
            emit("recording", on=self.mic.active)
        elif op == "approve":
            if self.pending and self.pending[0] == data.get("token"):
                future = self.pending[1]
                if not future.done():
                    future.set_result(data.get("allow") is True)
        elif op in ("stop", "reset"):
            self.cancel()
            if op == "reset":
                self.memory.clear()
                if self.mic:
                    self.mic.reset_detection()
                    emit("recording",on=False)
            else:
                self.disable_voice()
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
