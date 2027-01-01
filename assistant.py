"""Long-lived Airshift engine. The WPF UI talks over private stdin/stdout pipes."""
import asyncio
import tokenize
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
OBSERVERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="accessibility",
                               initializer=partial(pythoncom.CoInitializeEx, 0))
STOP = re.compile(r"(?:stop|cancel|abort|drop it|never mind|nevermind|stop it|"
                  r"leave it|leave that|forget it|forget that|forget about it)[.! ]*", re.I)
UNDO = re.compile(r"(?:please\s+)?(?:leave it|leave that|forget it|forget that|forget about it|"
                  r"never mind|nevermind|undo that|put it back|go back|take it back)[.! ]*", re.I)
LINK_TOKEN = re.compile(r"\{\{\s*link\s*(\d+)\s*\}\}",re.I)
FOLDER_REQUEST = re.compile(r"(?:please\s+)?(?:open|go to|show(?: me)?|navigate to)\s+(?:my\s+|the\s+)?(downloads|documents|pictures|music|videos|desktop|file explorer)(?: folder)?[.! ]*",re.I)
LAUNCH_ACTIONS = ("chrome","open_folder","open_app","taskbar_click","open_editor","create_file","write_note",
                  "rename_variable","find_media","play_media")


CORRECTION = re.compile(r"^(?:no[,. ]+)?(?:not (?:that|this|the right|the correct)|wrong\b|try again\b|that(?:'s| is) (?:wrong|not)|go back and try)",re.I)
TOPIC = re.compile(r"\b(?:post|article|thread|video|entry|item|message|document)\s+(?:which\s+is\s+|that\s+is\s+)?(?:about|on the topic of|rel\w* to|rea\w* to|regarding|titled)\s+(.+?)(?=\s+(?:on|in|from|and|then|by|under|with)\s+|$)",re.I)


def topic_of(request):
    match = TOPIC.search(request)
    if not match:
        return ""
    topic = re.sub(r"(?<=\w)\s+dot\s+(?=\w)",".",match[1],flags=re.I).strip(" .!?,'\"")
    return topic if 3<=len(topic)<=90 and len(topic.split())<=8 else ""


def topic_matches(topic,text):
    # Match the whole distinctive name, never just a common suffix such as "testing".
    words = re.findall(r"\w+",topic.casefold())
    if not words:
        return False
    if "." in topic and len(words)>=2 and " " not in topic:
        words = [words[-2]] if len(words[-2])>=4 else words
    compact = "".join(words)
    parts = re.findall(r"[^\W_]+",text.casefold())
    return any("".join(parts[i:j])==compact for i in range(len(parts))
               for j in range(i+1,min(len(parts),i+max(3,len(words)))+1))


def open_folder(name):
    if name in ("explorer","file explorer"):
        os.startfile(str(Path(os.environ["SystemRoot"])/"explorer.exe"))
        return
    path = local_media.shell_folder(name)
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


class Progress:
    """Per-request feedback, shared across model retries and input modes."""
    visual = {"move","drag","scroll","click","shortcut","type","enter","taskbar_click","ask","done","wait"}

    def __init__(self):
        self.misses = {}
        self.unavailable = set()
        self.retired = set()
        self.last = {}
        self.last_lookup = None
        self.idle_views = 0

    def compare(self,changed):
        self.last["screen_changed"] = changed
        if changed:
            self.idle_views = 0
        elif self.last.get("action") in ("wait","scroll","move","inspect"):
            self.idle_views += 1
            if self.idle_views>=2:
                self.last["next"] = ("No visible change. Inspect another control or panel. "
                                     "If a submission may still be loading, never resend it.")
        else:
            self.idle_views = 0

    def record(self, action, result):
        kind = action["action"]
        state = result["status"]
        if state in ("ended","stale"):
            return
        failed = state == "skipped" or result.get("no_progress", False)
        if kind in ("find_text","inspect","reveal") and state == "observed":
            lookup = (kind, action.get("value","").strip().casefold())
            failed = failed or self.last_lookup == lookup
            self.last_lookup = lookup
        if failed:
            self.misses[kind] = self.misses.get(kind,0)+1
            if kind not in self.visual and self.misses[kind]>=2:
                self.unavailable.add(kind)
                if kind in ("search","fill"):
                    self.unavailable.update(("search","fill"))
        elif state in ("attempted","verified") and kind not in ("move","scroll"):
            # A new interaction opens a new stage. Keep exhausted local scans retired.
            self.unavailable.intersection_update(self.retired)
            self.misses.clear()
            self.last_lookup = None
        elif state == "observed" and not failed:
            self.misses.pop(kind,None)
        self.last = {"action":kind, "outcome":"no progress" if failed else state,
                     "unsuccessful_attempts":self.misses.get(kind,0)}
        if failed and kind=="find_text":
            self.last["next"] = "Check more of the requested list by scrolling inside it if needed."
        elif failed:
            self.last["next"] = ("Use the visible UI or another approach. Check previous effects first. "
                                 "Do not repeat any already issued input or bypass a permission.")

    def retire(self,*names):
        self.retired.update(names)
        self.unavailable.update(names)

    def hints(self, hints):
        if self.last or self.unavailable:
            hints["progress"] = dict(self.last,unavailable=sorted(self.unavailable))
        if self.unavailable:
            hints["allowed_actions"] = [k for k in hints.get("allowed_actions",controls.ACTIONS)
                                        if k not in self.unavailable]
        return hints


class Task:
    def __init__(self, session, command="", audio=None):
        self.session = session
        self.command = command
        self.outcome = "interrupted"
        self.relation = None
        self.profile_seen = False
        self.scope_logged = None
        self.targets = {}
        self.retry_used = set()
        self.audio = audio if audio is not None else []
        self.voice = audio is not None
        self.voice_committed = False
        self.speech_ended = False
        self.spoken = ""
        self.clean_request = ""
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
        self.scan = None
        self.list_rows = {}
        self.missed_links = deque(maxlen=6)
        self.candidate = None
        self.tab_probe = None
        self.inspected = deque(maxlen=10)
        self.check_navigation = False
        self.navigation_title = None
        self.input_epoch = 0
        self.scroll_run = 0
        self.direction = None
        self.reversals = 0
        self.picker_checks = 0
        self.created = {}
        self.saved_links = {}
        self.last_field = None
        self.last_field_id = None
        self.last_field_host = None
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
        self.media_searches = 0
        self.dismiss_tried = set()
        self.dismiss_candidates = []
        self.dismiss_count = 0
        self.rejected_count = 0
        self.undo = None
        self.early_launched = set()
        self.progress = Progress()
        self.capture_lock = asyncio.Lock()
        self.refresh_video = asyncio.Event()
        self.frame_ready = asyncio.Event()
        self.post_view = None
        self.initial_observation = None
        self.media_observation = None
        self.media_launch_result = ""
        self.voice_initial_rows = None
        self.library = local_media.Library()
        self.note = None
        self.note_written = False

    def live_connected(self, reused):
        emit("timing",text="Live · "+("reused connection" if reused else "new connection"))

    def live_timing(self, action, image, hints):
        emit("timing",text=f"Live · action {action:.2f}s · new frame {image:.2f}s · screen checks/upload {hints:.2f}s")

    @staticmethod
    def probe_tab(handle):
        # Optional observation only. Never delay input or infer a tab from a failed read.
        try:
            return controls.tab_identity(handle)
        except Exception:
            return None

    def source_tab(self):
        probe = self.tab_probe
        return probe.result() if probe and probe.done() and not probe.cancelled() else None

    async def read_controls(self, handle):
        if not handle or controls.restricted_surface(handle):
            return []
        chrome = controls.is_chrome(handle)
        item = self.candidate
        if chrome and item and item["tab"] and item["source"][0]==handle:
            item["probe"] = asyncio.get_running_loop().run_in_executor(OBSERVERS,self.probe_tab,handle)
        fn = browser.visible_controls if chrome else controls.visible_app_controls
        topic = topic_of(self.goal()) if chrome else ""
        if topic:
            fn = partial(fn,matches=partial(topic_matches,topic))
        budget = .75 if chrome else .38
        deadline = time.monotonic()+budget
        try:
            return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
                OBSERVERS, fn, handle, self.check, deadline),budget+.08)
        except Exception:
            self.check()
            return []

    async def observe_with_hints(self):
        # UIA reads, pixel capture and JPEG encoding overlap. Never reuse a
        # background window's (or a previous page's) controls for dispatch.
        handle = controls.foreground()
        try:
            title = controls.win32gui.GetWindowText(handle)[:180] if handle else ""
        except controls.win32gui.error:
            handle,title = 0,""
        rows = asyncio.create_task(self.read_controls(handle))
        try:
            view = await self.observe()
            async def hints():
                if view.window and (handle,title)==(view.window,view.title):
                    return await self.screen_hints(view,await rows)
                rows.cancel()
                return await self.screen_hints(view)
            snapshot, _ = await asyncio.gather(hints(),asyncio.to_thread(view.encoded))
            return view,snapshot
        finally:
            rows.cancel()
            await asyncio.gather(rows,return_exceptions=True)

    async def screen_hints(self, view, rows=None):
        if not view:
            return {}
        surface = controls.restricted_surface(view.window)
        cursor = view.cursor_hint() if getattr(view,"cursor",None) is not None else None
        if surface or not view.window:
            available = [*LAUNCH_ACTIONS,"click","shortcut","wait","done","ask"]
            if view.window and getattr(self.session,"deletion_only",False):
                available.extend(["move","drag","scroll","enter"])
                if surface!="terminal":
                    available.append("type")
            return self.progress.hints({"input_surface": surface or "no foreground window","cursor":cursor,
                    "allowed_actions": available,
                    "instruction": "Use a Windows shortcut such as win+e or alt+tab, focus a visible window, "
                                   "use the taskbar or launch an app. Without a window only system shortcuts work."})
        hints = {"input_surface":"application"} if self.voice else {}
        if cursor is not None:
            hints["cursor"] = cursor
        if rows is None:
            rows = await self.read_controls(view.window)
        chrome = controls.is_chrome(view.window)
        if chrome:
            # Use the same bounded scan and existing dispatch hit-test for both modes.
            rows = [dict(row) for row in rows]
            for i,row in enumerate(rows,1):
                if row.get("label") and not row.get("disabled") and row["role"]!="Text":
                    row["id"] = f"{view.number}.{i}"
                    self.targets[row["id"]] = row
            if len(self.targets)>456:
                self.targets = {k:v for k,v in self.targets.items() if int(k.split(".")[0]) >= view.number-11}
            if any(r["role"] in ("Button","Hyperlink","MenuItem") and
                   re.fullmatch(r"edit (?:my )?profile|my posts|your posts",r.get("label",""),re.I)
                   for r in rows):
                self.profile_seen = True
            matches = [r for r in rows if r.get("topic_match")]
            if matches:
                hints["topic_hits"] = [{"id":r.get("id"),"role":r["role"],"y":r["y"],
                                        "clipped":r.get("clipped",False)} for r in matches[:6]]
                emit("timing",text="Topic evidence · "+", ".join(
                    f"{r.get('id') or 'text'} y={r['y']}" for r in matches[:6]))
            failed = [r["id"] for r in rows if "id" in r and
                      (view.window,view.title,r["label"]) in self.missed_links]
            if failed:
                hints["missed_targets"] = failed
                hints["next_candidate"] = ("These labels failed even if their IDs changed. Compare topic_hits and "
                    "the bottom of the screenshot. If only part of the item is visible, scroll down slightly "
                    "to expose its own title. Do not choose a link above it.")
            dismiss = [r["id"] for r in rows if r.get("dismiss") and "id" in r]
            if dismiss:
                hints["possible_dismiss_buttons"] = dismiss
                hints["overlay_hint"] = "Check whether a dialog covers the goal before using controls behind it."
            candidates = []
            for r in rows:
                if r.get("dismiss") and r.get("id") and not r.get("disabled") and controls.is_chrome(view.window):
                    label = r.get("label", "").strip()
                    ad = r.get("ad_skip") or re.fullmatch(
                        r"not now|maybe later|no thanks|dismiss|close\s+(?:ad|advertisement)", label, re.I)
                    if not ad:
                        continue
                    key = (label.casefold(), round(r["x"] / 15), round(r["y"] / 15))
                    if key not in self.dismiss_tried:
                        candidates.append((key, r))
            if candidates:
                hints["auto_skip_available"] = True
            self.dismiss_candidates = candidates
        else:
            self.dismiss_candidates = []
        if chrome:
            self.scan_feedback(view,rows,hints)
        hints["visible_controls"] = rows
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
                hints["visible_text"] = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(OBSERVERS,browser.visible_text,
                                                               view.window,self.check),1.1)
                if self.awaiting_reply:
                    hints["follow_up"] = ("If another message is requested, wait for a complete reply. "
                                          "Use the exact reply excerpt from visible_text as evidence in act. "
                                          "Typing indicators and your own messages are not evidence.")
        except Exception:
            self.check()
        if not chrome:
            chrome_only = {"search","fill","remember_link","navigate","inspect","follow","reveal","find_text",
                           "player_button","seek","close_tab"}
            hints["allowed_actions"] = [name for name in controls.ACTIONS if name not in chrome_only]
        return self.progress.hints(hints)

    def scan_feedback(self, view, rows, hints):
        # Reuse the bounded accessibility snapshot. No extra browser query.
        current = {(r["role"],r["label"]):r["y"] for r in rows
                   if r.get("label") and r["role"] in ("Hyperlink","ListItem","Button")}
        scan = self.scan
        if scan and scan["page"] != (view.window,view.title):
            self.scan = scan = None
        if scan:
            before = scan.pop("before",None)
            if before is not None:
                new = list(current.keys()-before.keys()) if before and current else []
                shifted = any(abs(current[k]-before[k])>15 for k in current.keys() & before.keys())
                observed = ("new labels" if new else "labels moved" if shifted else
                            "unchanged labels" if current and before else "unknown")
                scan["movement"] = observed
                scan["new_labels"] = [k[1] for k in sorted(new,key=current.get)[:5]]
                emit("timing",text=f"Scroll {scan['direction']} · {observed} · {len(new)} new labels")
            hints["list_scan"] = {k:v for k,v in scan.items() if k!="page"}
            hints["list_scan"]["guidance"] = (
                "If seeking an item in this list, check the newly visible rows. Continue within "
                "this list while new items appear. If unchanged, check the panel, loading or next page. "
                "A miss does not establish the end of a list.")
        self.candidate_feedback(view,current,hints)
        self.list_rows = current

    def note_candidate(self, view, label, explicit=False, tab=None):
        """Keep a task-local landmark without recording URLs or taking a new screenshot."""
        if not label or not getattr(view,"title",""):
            return
        links = [key for key in self.list_rows if key[0] in ("Hyperlink","ListItem")]
        if not explicit and not (self.scan or (not self.candidate and len(links)>=2 and topic_of(self.goal()))):
            return
        nearby = sorted(links,key=self.list_rows.get)
        index = next((i for i,k in enumerate(nearby) if k[1]==label),0)
        self.candidate = {"source":(view.window,view.title),"label":label[:85],"tab":tab,
                          "anchors":nearby[max(0,index-1):index+3],"away":False,"returning":False}

    def candidate_feedback(self, view, current, hints):
        page = (view.window,view.title)
        item = self.candidate
        if item:
            probe = item.pop("probe",None)
            active = probe.result() if probe and probe.done() and not probe.cancelled() else None
            tab = ("unknown" if not active or not item["tab"] or page[0]!=item["source"][0] else
                   "original" if active==item["tab"] else "different")
            same = page==item["source"] and tab!="different"
            anchors = item["anchors"]
            restored = any(k in current for k in anchors)
            if not same:
                item["away"] = True
            if same and restored and (item["away"] or item["returning"]):
                self.inspected.append((page,item["label"]))
                self.candidate = None
                emit("timing",text="Source list visible again · checking remaining items")
            else:
                guidance = ("Return already sent. Verify the list or wait. Do not send Back twice."
                            if item["returning"] else
                            "Check this candidate against the goal. If unrelated, return to the list: "
                            "same-tab detail = shortcut browserback once, overlay = dismiss it, "
                            "new tab/window = select the original. If already on the list, stay there.")
                if not item["returning"]:
                    if tab=="different" or page[0]!=item["source"][0]:
                        guidance = "If this matches, stay here and complete the goal. If unrelated, CLICK the original tab by title with x,y from the current screenshot. Browser tabs have no page target_id. Omit target_id. Keep both tabs open. No keyboard shortcut."
                    elif tab=="original" and not same:
                        guidance = "Check the BODY first. Even if the title is ambiguous, if the content matches, STAY and finish with done and evidence. Only for an unrelated detail in this same tab use shortcut value=browserback once."
                hints["candidate_check"] = {"opened":item["label"],"source_title":item["source"][1],"selected_tab":tab,
                    "source_window_changed":page[0]!=item["source"][0],"source_title_changed":not same and page[1]!=item["source"][1],
                    "nearby_labels":[k[1] for k in anchors],"source_landmark_visible":restored,
                    "return_sent":item["returning"],"guidance":guidance}
        seen = [label for source,label in self.inspected if source==page]
        if seen:
            hints["already_inspected"] = seen
            hints["resume"] = "Verify the original list and position. Continue with other items or scroll."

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

    def previous(self):
        history = getattr(self.session,"memory",())
        if not history or self.relation=="new":
            return None
        prior = history[-1]
        return prior if prior.get("expires",float("inf"))>time.monotonic() else None

    def goal(self):
        current = (self.command or self.spoken or self.clean_request).strip()
        prior = self.previous()
        if prior and not topic_of(current) and (CORRECTION.search(current) or
                (self.relation=="followup" and not prior.get("completed"))):
            return prior.get("goal") or prior["request"]
        return current

    def collection_scope(self):
        goal = self.goal()
        topic = topic_of(goal)
        if not topic or not re.search(r"\bmy\s+(?:[\w.-]+\s+)?(?:profile|account|posts|collection)\b",goal,re.I):
            return {}
        site = re.search(r"\b(?:open|visit|go to)\s+([a-z][\w.-]{2,})(?=[, ]+(?:and|then|find|go|search)\b)",goal,re.I)
        if not site:
            site = re.search(r"\bmy\s+([a-z][\w.-]{2,})\s+(?:profile|account)\b",goal,re.I)
        service = site[1].lower().strip(".") if site else ""
        if service in ("chrome","browser","the","my","this","that","profile","account","own"):
            service = ""
        return dict(service=service,topic=topic,source="signed-in user's collection",
                    profile_action_observed=self.profile_seen,
                    instruction="Verify the requested service and own collection before searching. Identify a matching item by title and evidence.")

    def opposite_click(self, target, view, action):
        """Do not let a repeat-blocked model undo the action it already did."""
        last = self.last_click
        if not target or not last or last.get("window") != view.window or not last.get("label"):
            return ""
        pairs = (("upvote","downvote"),("like","dislike"),("follow","unfollow"),
                 ("subscribe","unsubscribe"),("unmute","mute"),("play","pause"))
        previous = last["label"].casefold()
        current = (target.label or "").casefold()
        x, y = action.get("x"), action.get("y")
        for a, b in pairs:
            if (previous.startswith(a) and current.startswith(b)) or (previous.startswith(b) and current.startswith(a)):
                # Only nearby controls on the same row or block count as opposites.
                if x is None or y is None or abs(x - last.get("x", -999)) > 120 or abs(y - last.get("y", -999)) > 80:
                    continue
                request = (self.command or self.spoken or "").casefold()
                wanted = a if current.startswith(a) else b
                if re.search(rf"\b{wanted}\b", request):
                    return ""
                return (f"{last['label']!r} was already clicked. Do not click the opposite "
                        f"{target.label!r}. Verify the result and finish if the goal is complete.")
        return ""

    def reversal_guard(self, target, view, action):
        try:
            return self.opposite_click(target, view, action)
        except Exception:
            return ""

    def same_click_target(self, view, chosen, target):
        if not target:
            return False
        def normalized(label):
            return " ".join(re.sub(r"[\u200e\u200f\u2066-\u2069]","",label).casefold().split())
        actual = normalized(target.label.strip()[:85])
        if actual==normalized(chosen["label"]):
            return True
        # A nested icon may share the center of its labelled button. Require
        # that exact parent at this frame and point, never a substring alone.
        part = normalized(chosen["label"])
        short,long = sorted((actual,part),key=len)
        roles = ("Image","Group","Button","MenuItem")
        if (target.role in roles and chosen["role"] in roles and short
                and self.targets.get(chosen.get("id"))==chosen
                and (long.startswith(short+" ") or long.endswith(" "+short))
                and any(key.startswith(f"{view.number}.") and r["role"] in roles
                        and abs(r["x"]-chosen["x"])<=5 and abs(r["y"]-chosen["y"])<=3
                        and normalized(r["label"])==actual
                        for key,r in self.targets.items())):
            return True
        # The same link can expose a longer label that adds a site name or
        # snippet. Accept a strong word overlap at the same measured point.
        a_words = set(re.findall(r"\w+", actual))
        b_words = set(re.findall(r"\w+", part))
        if a_words and b_words:
            overlap = len(a_words & b_words)
            if overlap >= 5 and overlap / min(len(a_words), len(b_words)) >= 0.6:
                return True
        return False

    def topic_guard(self,label,url=""):
        topic = topic_of(self.goal())
        if not topic or topic_matches(topic,label+" "+url):
            return ""
        # Short navigation controls are often intermediate steps to the list.
        if len(label.split())<4 or re.search(r"\b(?:profile|avatar|menu|see more|next page|show more)\b",label,re.I):
            return ""
        return (f"Candidate {label[:100]!r} lacks evidence for {topic!r}. "
                "Search within the requested collection, inspect other links or scroll. "
                "Check lower visible items. If the body gives real clues despite an ambiguous title, "
                "set exploring=true and verify the opened detail before completion.")

    async def verify_topic(self,view,action):
        topic = topic_of(self.goal())
        if not topic or (self.saved_links and action["action"]=="done") or not controls.is_chrome(view.window):
            return True
        scoped = self.collection_scope()
        if topic_matches(topic,view.title) and not (scoped and re.search(r"\bsearch(?: results)?\b",view.title,re.I)):
            return True
        excerpt = action.get("evidence","").strip()
        if not topic_matches(topic,excerpt) or (scoped and excerpt.casefold()==topic.casefold()):
            return False
        try:
            text = await asyncio.wait_for(windows_call(browser.visible_text,view.window,self.check),1.4)
            return (controls.foreground()==view.window and
                    controls.win32gui.GetWindowText(view.window)[:180]==view.title and
                    " ".join(excerpt.casefold().split()) in " ".join(text.casefold().split()))
        except (Refused,TimeoutError):
            self.check()
            return False

    def link_hints(self):
        return {key:{"title":title,"host":permissions.origin(url)}
                for key,(url,title) in self.saved_links.items()}

    def expand_links(self,text):
        def resolve(match):
            token = "{{link"+match.group(1)+"}}"
            if token not in self.saved_links:
                raise controls.Changed("Unknown link token. Check saved_links or remember_link on the source page.")
            return self.saved_links[token][0]
        return LINK_TOKEN.sub(resolve,text)

    async def remember_link(self,view):
        try:
            url = await asyncio.wait_for(windows_call(browser.current_link,view,self.check),3)
        except (TimeoutError,Refused) as error:
            self.check()
            return self.skipped("remember_link",str(error) or "Chrome did not return its address. Check the tab.")
        self.check()
        token = next((k for k,v in self.saved_links.items() if v[0]==url),None)
        if token:
            return self.skipped("remember_link",f"Link already saved as {token}. Continue to the destination.",retry=False)
        token = "{{link"+str(len(self.saved_links)+1)+"}}"
        self.saved_links[token] = (url,view.title)
        self.progress.unavailable.add("remember_link")
        self.last_action = self.sequence
        detail = (f"Saved the verified link as {token}. Use that exact token inside the message on "
                  "the requested destination. No clipboard shortcut needed.")
        self.steps.append(detail)
        emit("timing",text=f"Link saved · {permissions.origin(url)} · {token}")
        return {"status":"observed","instruction":detail,"saved_links":self.link_hints()}

    def prior_context(self):
        prior = self.previous()
        if not prior:
            return []
        current = (self.command or self.spoken).strip()
        if self.relation=="correction" or CORRECTION.search(current):
            return [{"request":prior.get("goal") or prior["request"],
                     "result":"Rejected. Apply the current correction and verify again."}]
        if prior.get("completed") and current and self.relation!="followup" and not re.search(
                r"\b(it|that|this|same|previous|there|its|continue|again|instead|those|them|one|other|"
                r"also|another|more|less|next|last|earlier|first|second|third|former|latter)\b",current,re.I):
            return []
        summary = {"status":prior.get("status","completed" if prior.get("completed") else "interrupted"),
                   "request":prior["request"][:420]}
        if prior.get("goal") and prior["goal"]!=prior["request"]:
            summary["goal"] = prior["goal"][:420]
        if prior.get("result"):
            summary["result"] = prior["result"][:360]
        if not prior.get("completed"):
            summary["recent_steps"] = prior.get("recent_steps",[])[-2:]
        return [summary]

    def context(self):
        return {"saved_links":self.link_hints(),
                "conversation": self.prior_context(),
                "active_goal": self.goal(),
                "collection_scope": self.collection_scope(),
                "required_topic": topic_of(self.goal()),
                "page_links": self.inventory.describe() if self.inventory else {},
                "verified_files": list(self.created.values()),
                "current_request": self.command or self.spoken or self.clean_request,
                "local_media": self.media_observation,
                "last_python_draft": getattr(self.session,"last_python_draft",None) and self.session.last_python_draft[0],
                "this_task": [entry[:700] for entry in list(self.steps)[-8:]]}

    def stop_requested(self):
        return STOP.fullmatch(self.spoken) is not None

    async def rename_variable(self, old, new):
        draft = getattr(self.session,"last_python_draft",None)
        if not draft:
            raise Refused("There is no Python draft from this Airshift session to edit.")
        await self.authorize(self.policy.rule("files"),dict(title="Rename Python variable",handle=0,detail=draft[0]))
        try:
            edited,count = await windows_call(drafts.rename_python,draft,old,new,self.check)
        except (OSError,SyntaxError,tokenize.TokenError):
            raise Refused("I could not update the saved Python draft.") from None
        self.session.last_python_draft = (draft[0],edited)
        self.finish(f"Renamed {old} to {new} in the saved {draft[0]} ({count} references).")

    async def launch(self, kind, value):
        key = (kind,value.casefold())
        if key in self.opened_apps:
            raise controls.Changed("Already requested this launch. Check the result.")
        await self.authorize(self.policy.rule("windows"),dict(title="Open "+value,handle=0,detail=value))
        self.check()
        try:
            await windows_call(open_folder if kind=="open_folder" else open_app,value)
        except (OSError,Refused):
            self.check()
            raise controls.Changed("Windows could not open that destination. Use the visible desktop or taskbar.") from None
        self.opened_apps.add(key)
        result = f"Asked Windows to open {value.capitalize() if kind=='open_folder' else value}."
        self.steps.append(result)
        status(result)
        return result

    async def early_voice_launch(self):
        """Start the first complete launch clause while the user is still speaking."""
        if self.speech_ended or self.voice_committed or self.reviewing:
            return
        speech = self.spoken.strip()
        if not speech:
            return
        # Use only the first clause so a correction later in the sentence can
        # still change the rest of the request.
        clause = re.split(r"\s*,?\s+(?:and then|then|and)\s+", speech, maxsplit=1)[0]
        clause = clause[0].upper() + clause[1:] if clause else clause
        folder = FOLDER_REQUEST.fullmatch(clause)
        app = re.fullmatch(r"(?:please\s+)?(?:open|launch)\s+(?:google\s+)?(chrome|file explorer|notepad)",clause,re.I)
        site = re.fullmatch(
            r"(?:please\s+)?(?:open|go to|visit|take me to)\s+"
            r"(reddit|youtube|gmail|google|kaggle|github|twitter|x|instagram|facebook|"
            r"spotify|netflix|whatsapp|chatgpt|gemini|maps|amazon|linkedin|wikipedia|"
            r"[a-z0-9-]+\.(?:com|org|net|io|in|co|dev))[.! ]*", clause, re.I)
        if not (folder or app or (site and self.policy.modes["windows"]=="allow")):
            return
        if self.policy.modes["windows"]!="allow":
            return
        try:
            if folder:
                key = ("open_folder",folder[1].lower())
                if key in self.early_launched:
                    return
                await self.launch("open_folder",folder[1].lower())
                self.voice_committed = True
            elif app:
                value = {"chrome":"google chrome","notepad":"notepad","file explorer":"explorer"}[app[1].casefold()]
                key = ("open_app",value)
                if key in self.early_launched:
                    return
                if value=="explorer":
                    await self.launch("open_folder","explorer")
                else:
                    await self.launch("open_app",{"google chrome":"Google Chrome","notepad":"Notepad"}[value])
                self.voice_committed = True
            else:
                # Opening Chrome early saves the first round trip. The model
                # still owns the address and the remaining steps.
                key = ("chrome","early")
                if key in self.early_launched:
                    return
                if controls.is_chrome(controls.foreground()):
                    self.early_launched.add(key)
                    return
                await self.authorize(self.policy.rule("windows"),
                                     dict(title="Open Chrome",handle=0,detail="Open a regular blank tab"))
                self.early_launched.add(key)
                await windows_call(self.launch_chrome)
        except Refused:
            return
        self.early_launched.add(key)
        self.last_action = self.sequence

    @staticmethod
    def launch_chrome():
        import subprocess
        subprocess.Popen([controls.chrome_path(), "about:blank"])

    async def observe(self):
        async with self.capture_lock:
            return await self.capture_view()

    async def capture_view(self):
        self.check()
        available = await self.restore_target()
        number = self.sequence + 1
        if available:
            view = await asyncio.to_thread(controls.capture,number,self.session.ui_pid)
        else:
            view = await asyncio.to_thread(controls.capture,number,self.session.ui_pid,no_target=True)
        if not view.window and controls.panel_active(self.session.ui_pid):
            # The floating bar briefly held focus. Give it one quiet retry so a
            # live click is not rejected as a missing target window.
            await asyncio.sleep(.12)
            self.check()
            if await self.restore_target():
                view = await asyncio.to_thread(controls.capture,number,self.session.ui_pid)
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

    async def undo_last(self):
        """Gracefully reverse one recent browser step after 'leave it' or 'forget it'."""
        self.check()
        item = self.undo
        if not item:
            return False
        kind, _window = item
        try:
            if kind == "back":
                message = await windows_call(controls.undo_browser_back)
            else:
                message = await windows_call(controls.undo_close_tab)
        except Refused as error:
            self.finish("Stopped. " + str(error), "interrupted")
            return True
        self.undo = None
        self.finish(message + " Stopped as requested.", "interrupted")
        return True

    def finish(self, report, outcome="completed"):
        self.check()
        self.outcome = outcome
        self.report = report
        self.running = False
        self.frames.clear()
        if outcome!="background" or report:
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

    @staticmethod
    def click_gesture(action):
        return (action.get("value",""),action.get("modifiers",""),action.get("repeat",1),action.get("duration_ms",0))

    def prevent_repeat(self, view, action):
        """A changed or repeated action never inherits a grant or triggers a prompt loop."""
        kind = action["action"]
        if kind == "scroll":
            return
        point = view.point(action) if kind in ("click","drag") else None
        value = action.get("value","")
        if point:
            value = (self.click_gesture(action),action.get("x2"),action.get("y2"))
        epoch = self.input_epoch if kind in ("enter","click","drag") else None
        if kind=="shortcut":
            # Keyboard input is debounced to one press per observed view. A newer
            # view after a real screen change may need the same key again, so a
            # repeated Enter or arrow press is never locked for the whole task.
            epoch = view.number
        identity = (view.window,kind,value,epoch)
        for prior, location in self.reviewed:
            if prior != identity:
                continue
            if not point or max(abs(a - b) for a, b in zip(point, location)) <= 28:
                raise controls.Repeated("That input was already issued. Check its effect or use a different control.")
        self.reviewed.append((identity, point))

    def skipped(self, name, error, reviewed=False, retry=True, budget=True):
        # Only called for pre-input changes. An issued click never loses its guard.
        if reviewed:
            self.reviewed.pop()
        if budget:
            self.replans += 1
            if self.replans > 10:
                raise Refused(f"Could not safely complete {name} after ten fresh views. {error}")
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
        if self.check_navigation and changed and previous.window==view.window:
            self.check_navigation = False
            self.navigation_title = None
        self.progress.compare(changed or delta>=1)
        feedback = {}
        last = self.last_click
        if last and last["frame"] == previous.number and view.number > previous.number:
            x,y = previous.location(previous.point(last))
            box = (x-32,y-24,x+32,y+24)
            local = controls.difference(previous.image.crop(box),view.image.crop(box))
            label = last["label"]
            key = (previous.window,last["role"],label.casefold())
            eligible = (last.get("simple") and label and
                        (last["role"] in ("Edit","ComboBox") or re.search(
                            r"\b(menu|avatar|profile|dropdown|expand|search)\b",label,re.I))
                        and not permissions.RISK.search(label) and not permissions.DELETION.search(label)
                        and not re.search(r"\b(submit|send|buy|confirm|sign in|delete)\b",label,re.I))
            retry = False
            if eligible and key not in self.retry_used and self.reviewed and self.reviewed[-1][0][1]=="click":
                self.reviewed.pop()
                self.last_control = None
                self.retry_used.add(key)
                retry = True
            feedback = {"clicked_label":label,"pixels_near_click_changed":local>=1,
                        "menu_or_field_retry_available":retry,
                        "guidance":"Check focus, menus and overlays first. Pixel changes may be animation."}
        return {**feedback,"previous_view": previous.number, "window_or_title_changed": changed,
                "visible_change": "small or none" if delta < 1 else "detected",
                "check": "Compare the outcome to the goal. A screen change alone does not prove success."}

    async def page_step(self, view, action, *, exploring=False):
        name = action["action"]
        handle = view.window
        if not controls.is_chrome(handle):
            return self.skipped(name,"Use visible controls in this application.")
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
                mismatch = self.topic_guard(link.title,link.url)
                if name=="follow" and mismatch and not exploring:
                    return self.skipped(name,mismatch,retry=False)
                status("Locating the selected link…")
                reviewed = False
                try:
                    await windows_call(browser.locate, inventory, link, self.check)
                    if name == "follow":
                        self.prevent_repeat(view, dict(action, value=link.url))
                        reviewed = True
                        destination = self.policy.navigation(link.url, link.title)
                        reason = action.get("reason","")
                        rule = (self.policy.visible_click(link.title,link.url,reason,destination)
                                if getattr(self.session,"deletion_only",False) else
                                self.policy.pointer(destination,link.title,link.url,reason))
                        await self.authorize(rule,
                                             {"title": "Open this link", "handle": handle,
                                              "detail": link.title[:180] + "\n" + link.url})
                        source_tab = self.source_tab()
                        result = await windows_call(browser.follow, inventory, link, self.check)
                        self.note_candidate(view,link.title,exploring,source_tab)
                        self.undo = ("back", handle)
                        self.check_navigation = True
                        self.navigation_title = (handle,getattr(view,"title",""))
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
        missed = ((name=="find_text" and result.startswith(("No accessible","Match found but"))) or
                  (name=="inspect" and not (self.inventory.links or self.inventory.matches)))
        if name=="find_text" and missed:
            self.scan = {"page":(view.window,view.title),"lookup":"No verified match in loaded text"}
            emit("timing",text="Text lookup · no verified match in loaded content")
        return {"status": "observed", "instruction": result,"no_progress":missed,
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
        self.check()
        if isinstance(action,dict) and "turn" in action:
            action = action.copy()
            relation = action.pop("turn")
            if self.relation is None and relation in ("new","followup","correction"):
                self.relation = relation
                emit("timing",text="Context · "+relation)
            if relation in ("refused","background"):
                if relation=="background" and self.voice:
                    self.finish("", "background")
                else:
                    self.finish(str(action.get("reason") or "Request declined.")[:1200],"refused")
                return {"status":"ended","report":self.report}
        if kind=="follow":
            # Live sometimes returns a visible hyperlink ID instead of an inventory key.
            ref = action.get("target_id") or action.get("value")
            row = self.targets.get(ref) if isinstance(ref,str) else None
            if (row and row["role"]=="Hyperlink"
                    and action.get("value","") in ("",ref,row["label"])):
                kind = "click"
                action = dict(action,action=kind,target_id=ref,value="")
        scope = self.collection_scope()
        if scope and self.scope_logged!=(scope["service"],scope["topic"]):
            self.scope_logged = (scope["service"],scope["topic"])
            emit("timing",text=f"Profile search · {scope['service'] or 'current site'} · {scope['topic']}")
        if kind in ("search","fill") and not action.get("target_id") and "x" not in action and "y" not in action:
            fields = [k for k,r in self.targets.items() if k.startswith(f"{action.get('frame')}.")
                      and r["role"] in ("Edit","ComboBox") and
                      (permissions.SEARCH.search(r["label"]) if kind=="search" else r.get("focused"))]
            if len(fields)==1:
                action = dict(action,target_id=fields[0])
        if kind in ("click","search","fill") and action.get("target_id"):
            ref = action["target_id"]
            row = self.targets.get(ref) if isinstance(ref,str) else None
            frame = str(action.get("frame"))
            new_ref = ref if row and ref.split(".")[0]==frame else None
            if not new_ref and isinstance(ref,str):
                old = row
                candidates = [(k,r) for k,r in self.targets.items() if k.split(".")[0]==frame]
                if old:
                    # The control moved to a newer frame. Relocate it by role and
                    # label, never by its old numeric position alone.
                    same = [(k,r) for k,r in candidates
                            if r.get("role")==old.get("role") and r.get("label")==old.get("label")]
                    if same:
                        new_ref, row = min(same, key=lambda kr: abs(kr[1]["x"]-old["x"])+abs(kr[1]["y"]-old["y"]))
                else:
                    suffix = ref.split(".")[-1]
                    guess = f"{frame}.{suffix}"
                    if guess in self.targets:
                        new_ref, row = guess, self.targets[guess]
            if not new_ref or not row:
                # A stale ID with usable coordinates is not a dead end.
                if type(action.get("x")) is int and type(action.get("y")) is int:
                    emit("timing", text=f"Stale control ID {ref} dropped · using ({action['x']}, {action['y']})")
                    action = {k:v for k,v in action.items() if k!="target_id"}
                else:
                    return self.skipped(kind,"Expired control ID. Use a visible ID from the newest frame "
                                        "or give x,y coordinates for the visible control.")
            else:
                if new_ref != ref:
                    emit("timing", text=f"Relocated control {ref} to {new_ref}")
                if "x" in action and "y" in action and (action["x"],action["y"])!=(row["x"],row["y"]):
                    emit("timing",text=f"Model point ({action['x']}, {action['y']}) overridden by ID {new_ref}")
                action = dict(action,target_id=new_ref,x=row["x"],y=row["y"],relative=False)
        if isinstance(kind,str) and kind in self.progress.unavailable:
            result = self.skipped(kind,"Helper exhausted. Continue through visible controls or another route.")
        else:
            result = await self._step(action)
        if self.voice and self.running:
            result["active_goal"] = self.goal()
            result["required_topic"] = topic_of(self.goal())
            if scope:
                result["collection_scope"] = self.collection_scope()
        if self.saved_links and self.voice:
            result["saved_links"] = self.link_hints()
        if isinstance(kind,str) and kind in controls.ACTIONS:
            self.progress.record(action,result)
            if self.running and self.before is None and result["status"]!="stale":
                self.before = next((v for v in self.frames if v.number==action.get("frame")),None)
            if result["status"]=="stale":
                emit("timing",text=f"Old view · use view {self.shared}")
            elif self.progress.last.get("outcome")=="no progress" and self.running:
                emit("timing",text=f"{kind} · no progress · trying another route")
        return result

    async def _step(self, action):
        kind = action.get("action") if isinstance(action,dict) else None
        if isinstance(kind,str) and kind in controls.ACTIONS:
            coords = (f" ({action.get('x')}, {action.get('y')})"
                      if kind in controls.POINT or kind in ("search","fill","taskbar_click") else "")
            if kind=="scroll":
                coords += f" · {action.get('value')} · {action.get('repeat','default')} notches"
            if kind=="click" and action.get("target_id"):
                coords += f" · ID {action['target_id']}"
            if kind=="shortcut":
                try:
                    keys = controls.chord(str(action.get("value","")))
                    coords = " · "+("+".join(keys) if len(keys)>1 or len(keys[0])>1 else "character")
                except controls.Changed:
                    pass
            if kind=="click" and action.get("value") in ("double","right","middle","triple"):
                coords += " · "+action["value"]
            emit("timing", text=f"Model · view {action.get('frame','?')} · {kind}{coords}")
        self.tab_probe = None
        if kind in ("click","follow") and (action.get("exploring") or self.scan or
                (self.list_rows and topic_of(self.goal()))):
            source = next((v for v in self.frames if v.number==action.get("frame")),None)
            if source and controls.is_chrome(source.window):
                self.tab_probe = asyncio.get_running_loop().run_in_executor(OBSERVERS,self.probe_tab,source.window)
        try:
            result = await self.execute_step(action)
        except controls.Repeated as error:
            if action["action"] == "click":
                self.retry_click = (action["x"],action["y"])
                self.repeat_count += 1
                self.needs_survey = self.repeat_count >= 2
                self.last_action = self.sequence
                detail = (f"That control at {self.retry_click} was already clicked once. Do not click it again "
                          "or the opposite control. Verify the result; use done if the goal is complete, "
                          "otherwise choose a clearly different control.")
                return self.skipped("click", detail, retry=False, budget=False)
            detail = (f"That {action['action']} was already issued on this view. Check its effect on the "
                      "new view before repeating it.")
            return self.skipped(action["action"], detail, retry=False, budget=False)
        if kind=="scroll" and result["status"] in ("attempted","observed") and self.before:
            view = self.before
            self.scan = {"page":(view.window,view.title),"direction":action.get("value"),
                         "before":self.list_rows,"scrolls":self.scroll_run}
        elif result["status"] in ("attempted","verified") and kind!="move":
            self.scan = None
        elif kind=="find_text" and result["status"]=="observed" and not result.get("no_progress"):
            self.scan = None
        if kind in ("inspect","scroll","find_text","wait") and result["status"] != "skipped":
            self.needs_survey = False
        if result["status"] in ("attempted","verified") and kind not in ("move","scroll"):
            self.needs_survey = False
            self.retry_click = None
            self.repeat_count = 0
            if kind != "click":
                self.last_click = None
                self.last_control = None
        if result["status"] in ("verified", "observed", "attempted"):
            self.rejected_point = None
            self.rejected_count = 0
            if action["action"] != "inspect":
                self.replans = 0
        if result["status"] == "skipped" and self.hover:
            await asyncio.sleep(.08)
        return result

    async def field_sequence(self, view, plan):
        """A single model decision, separate checks and grants for every input."""
        handle = view.window
        if not controls.is_chrome(handle) or self.awaiting_reply:
            return self.skipped(plan["action"],"Inspect the active page and use individual actions.")
        point = view.point(plan)
        try:
            target = await windows_call(browser.click_target,handle,point)
        except controls.Changed as error:
            return self.skipped(plan["action"],error)
        if (not target or target.role not in ("Edit","ComboBox") or not target.rid
                or controls.root_at(point)!=handle):
            # Some pages and new-tab search boxes do not expose a verified HTTPS
            # page to UIA. The per-step policy still decides whether typing is
            # allowed, so do not reject an editable field only for that reason.
            return self.skipped(plan["action"],"Choose an editable field, or click it once then type on the new view.")
        query = plan["value"]
        submit = plan["action"]=="search"
        def pause(message):
            self.steps.append(message)
            status(message)
            return {"status":"observed","no_progress":True,"instruction":message}
        def part(name,value=""):
            return dict(action=name,value=value,reason=plan["reason"],frame=view.number)

        # Only click the verified field, never a search opener, button or other guessed target.
        field = await windows_call(browser.keyboard_target,handle)
        if not field or field[1:3]!=(target.rid,target.page):
            click = dict(part("click"),x=plan["x"],y=plan["y"])
            result = await self.execute_step(click,local=view,expected_target=target)
            if result["status"]!="attempted":
                return result
            if self.voice:
                self.voice_committed = True
        baseline = None
        for name, value in ([("type",query),("enter","")] if submit else [("type",query)]):
            self.check()
            current = await asyncio.to_thread(controls.capture,view.number,self.session.ui_pid)
            if (current.window,current.title,current.size)!=(handle,view.title,view.size):
                return pause("Window or page changed. Inspect the new view before continuing.")
            field = await windows_call(browser.keyboard_target,handle)
            if (not field or field[1:3]!=(target.rid,target.page)
                    or field[3]!=("" if name=="type" else query)):
                return pause("Focus, page or text changed. Check the field and any live results.")
            step = part(name,value)
            if name=="type":
                step["evidence"] = plan.get("evidence","")
                baseline = current
            elif (not self.entry or self.entry.kind!="search"
                  or controls.difference(baseline.image,current.image)>1):
                return pause("Query entered. Check suggestions or results before submitting.")
            rule = self.policy.keyboard(step,handle,field,self.entry)
            link_message = (not submit and rule.key=="compose" and LINK_TOKEN.search(query))
            if (not rule.eligible and not link_message) or rule.key not in (("search",) if submit else ("search","compose")):
                return pause("Field not verified for combined input. Inspect it and use individual steps.")
            result = await self.execute_step(step,local=current,expected_field=field)
            if result["status"]!="attempted":
                return result
            if self.voice:
                self.voice_committed = True
        return result

    async def execute_step(self, action, *, local=None, expected_target=None, expected_field=None):
        self.check()
        link_template = None
        chosen = self.targets.get(action.get("target_id")) if isinstance(action,dict) and isinstance(action.get("target_id"),str) else None
        exploring = False
        if isinstance(action,dict) and ("target_id" in action or "exploring" in action):
            action = action.copy()
            action.pop("target_id",None)
            exploring = action.pop("exploring",False) is True
        try:
            action = controls.checked(action)
            if action["action"] in ("type","write_note") and LINK_TOKEN.search(action["value"]):
                link_template = action["value"]
                action = controls.checked(dict(action,value=self.expand_links(link_template)))
            if action["action"]=="done" and LINK_TOKEN.search(action["reason"]):
                action = controls.checked(dict(action,reason=self.expand_links(action["reason"])))
        except controls.Changed as error:
            return self.skipped(action["action"],error,retry=False)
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
            # Only model schema validation runs inside this try block. Runtime
            # errors, explicit denials and uncertain writes never take this path.
            proposed = action.get("action") if isinstance(action,dict) else None
            name = proposed if isinstance(proposed,str) and proposed in controls.ACTIONS else "proposal"
            return self.skipped(name,f"{error} No input sent. Correct the arguments or use another visible action.",
                                retry=False)
        name = action["action"]
        if local is None:
            self.attempts += 1
        if self.attempts > 36:
            raise Refused("Step limit reached. Review the screen and send a follow-up.")
        view = local or next((v for v in self.frames if v.number == action["frame"]), None)
        if local is None and (not view or view.number <= self.last_action or time.monotonic() - view.captured > 28
                              or (self.voice and view.number > self.shared)):
            self.failures += 1
            if self.failures > 3:
                raise Refused("The model lost track of the screen. Please retry.")
            self.steps.append("Rejected stale frame. Use the newest VIEW number.")
            return {"status": "stale", "instruction": self.steps[-1]}
        self.failures = 0
        if action.get("relative"):
            try:
                action = view.absolute(action)
            except controls.Changed as error:
                return self.skipped(name,error)
        if name=="shortcut" and action["value"]=="enter" and not action.get("duration_ms"):
            name = "enter"
            action = dict(action,action=name,value="")
        if name=="shortcut" and not view.window and controls.system_chord(action):
            await self.authorize(self.policy.gesture(action),dict(title="Windows shortcut",handle=0,detail=action["value"]))
            try:
                if self.voice:
                    self.voice_committed = True
                await windows_call(controls.global_shortcut,action,self.session.ui_pid,self.check)
            except controls.Changed as error:
                return self.skipped(name,error)
            self.last_action = self.sequence
            self.steps.append("Issued "+action["value"]+". Verify the new foreground window.")
            await asyncio.sleep(.18)
            return {"status":"attempted","instruction":self.steps[-1]}
        # A model can still choose coordinates for a control we know by name.
        if (name=="click" and not expected_target and controls.simple_click(action) and view.number==self.player_buttons[0]
                and controls.is_chrome(view.window) and "player_button" not in self.progress.unavailable):
            matching = [r for r in self.player_buttons[1] if abs(r["x"]-action["x"])<=5
                        and abs(r["y"]-action["y"])<=5]
            if len(matching)==1:
                name = "player_button"
                action = dict(action,action=name,value=matching[0]["label"].strip().lower())
        if self.voice_initial_rows and self.spoken:
            handle,title,rows = self.voice_initial_rows
            self.voice_initial_rows = None
            if (view.window,view.title)==(handle,title):
                self.playback.observe(self.spoken,view,rows)
        scope = self.collection_scope()
        if scope:
            service = scope["service"]
            if name=="navigate" and service and not self.profile_seen:
                host = permissions.origin(action["value"]) or ""
                if host and service not in host.split(".") and not (host==service or host.endswith("."+service)):
                    return self.skipped(name,f"The request specifies {service}. Navigate directly to that service before looking for the signed-in profile.",retry=False)
            if name in ("search","fill","type") and not self.profile_seen and topic_matches(scope["topic"],action["value"]):
                if not re.search(r"\b(profile|my posts|my account)\b",view.title,re.I):
                    return self.skipped(name,"First open the signed-in profile. A global query can return someone else's item.",retry=False)
            if name=="done" and not self.saved_links and controls.is_chrome(view.window):
                domains = re.findall(r"\b[\w-]+\.[a-z]{2,}\b",action["reason"],re.I)
                if "." in scope["topic"] and domains and not topic_matches(scope["topic"],action["reason"]):
                    return self.skipped(name,"The reported topic changed. Check the original collection_scope and verify the requested item.",retry=False)
            if name=="done" and not self.profile_seen and not re.search(r"\b(profile|my posts|my account)\b",view.title,re.I):
                return self.skipped(name,"Verify the signed-in collection and the matching item before finishing. If ownership is unclear, ask.",retry=False)
        if name == "done" and self.needs_survey:
            self.needs_survey = False
            self.last_action = self.sequence
            return self.skipped("done", "The previous action was blocked. Verify the actual end state. "
                                "An intended future step is not completion.", retry=False)
        if expected_target and (controls.root_at(view.point(action))!=view.window
                                or controls.foreground()!=view.window):
            return self.skipped(name,"The expected field is no longer visible.")
        if name=="click" and controls.taskbar_handle(view.point(action)):
            name = "taskbar_click"
        if name in ("click","drag"):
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
            permitted = name=="shortcut" or (getattr(self.session,"deletion_only",False)
                        and (name in controls.POINT or name=="enter" or (name=="type" and surface!="terminal")))
            if surface and not (available and view.window and permitted):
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
        if name in ("done","remember_link") and not await self.verify_topic(view,action):
            return self.skipped(name,f"No verified match for {topic_of(self.goal())!r} on this page. "
                                "Return to the requested list if necessary. Try find_text, inspect or scroll. "
                                "Provide the exact visible item excerpt in evidence, or ask if uncertain.",retry=False)
        if name=="remember_link":
            return await self.remember_link(view)
        if name in ("search","fill"):
            if name=="search" and LINK_TOKEN.search(action["value"]):
                return self.skipped(name,"Use type or fill for a message containing a link. Verify it before sending.")
            if name=="fill" and LINK_TOKEN.search(action["value"]):
                try:
                    self.expand_links(action["value"])
                except controls.Changed as error:
                    return self.skipped(name,error)
            return await self.field_sequence(view,action)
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
                    self.finish("A profile picker is still open. Which profile should I use to continue?","clarification")
                    return {"status":"ended","report":self.report}
                self.last_action = self.sequence
                self.steps.append("A profile picker is still visible. The destination is not reached. "
                                  "Select the requested profile or ask which to use. Continue the remaining goal.")
                return {"status":"observed","instruction":self.steps[-1]}
        if name in ("done", "ask"):
            outcome = "completed" if name=="done" else "clarification"
            if models.declined(action["reason"]):
                outcome = "refused"
            self.finish(action["reason"],outcome)
            return {"status": "ended", "report": self.report}
        self.stalls = self.stalls + 1 if name in ("wait", "inspect") else 0
        if self.stalls > 4:
            raise Refused("The task stopped making progress. Check the page and try again.")
        if name == "wait":
            await asyncio.sleep(.3)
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
        if name in ("inspect", "follow", "reveal", "find_text") or (
                name=="scroll" and action.get("value") in ("down","up") and not action.get("modifiers")
                and "repeat" not in action and controls.is_chrome(view.window)
                and "inspect" not in self.progress.unavailable):
            return await self.page_step(view, action, exploring=exploring)
        self.reading = False
        if name != "move":
            self.inventory = None
        self.last_action = self.sequence
        info = focus = field = None
        if name=="rename_variable":
            requested = drafts.RENAME.fullmatch((self.command or self.spoken).strip())
            if not requested or action["value"].split()!=list(requested.groups()):
                return self.skipped(name,"Use the two variable names specified in the request.")
            await self.rename_variable(*requested.groups())
            return {"status":"ended","report":self.report}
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
            # A follow-up such as "it is on desktop only" keeps the original
            # title from the active goal so the local search can still run.
            current = self.command or self.spoken or ""
            goal = self.goal()
            request = (goal + " " + current).strip() if goal and goal != current else current
            if self.media_launch_result:
                return self.skipped(name,"Player already launched. Verify the remaining goal visually.",retry=False)
            if name=="find_media":
                self.media_searches += 1
                if self.media_searches>=2:
                    self.progress.retire(name)
            await self.authorize(self.policy.rule("media"),dict(title="Find or play a local video",handle=0,detail=value))
            try:
                if name=="find_media":
                    choices = await asyncio.to_thread(self.library.find,value,request,self.check)
                    previous = self.media_observation["matches"] if self.media_observation else {}
                    matches = {**previous,**choices}
                    self.media_observation = {"query":value,"matches":matches,"searches":self.media_searches}
                    emit("timing",text=f"Local media · {value[:95]} · {len(matches)} matching file(s)")
                    result = ("Use a matching ID or inspect the folder visually if ambiguous. "
                              if matches else "No match. Use File Explorer and navigate visually. ")
                    if matches:
                        self.progress.retire(name)
                else:
                    result = await asyncio.to_thread(self.library.play,value,request,self.check)
            except (controls.Refused,OSError) as error:
                self.check()
                message = str(error) if isinstance(error,Refused) else "Local media unavailable."
                return self.skipped(name,message+" Inspect File Explorer visually.",retry=False)
            if name=="find_media":
                self.steps.append(f"Local media search returned {len(matches)} candidates. "
                                  "Use a matching ID or navigate File Explorer visually.")
                self.last_action = self.sequence
                return {"status":"observed","instruction":result,"no_progress":not matches,
                        "local_media":self.media_observation}
            else:
                self.media_launch_result = result
                self.progress.retire("find_media","play_media")
                status(result)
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
            if self.voice:
                self.voice_committed = True
            try:
                self.note = await windows_call(drafts.note,value,self.check,self.cancelled,self.note)
            except controls.Changed as error:
                return self.skipped(name,error,retry=False)
            self.note_written = bool(value)
            result = ("Verified exact text in the new unsaved Notepad tab. Do not write again." if value else
                      "Verified a new blank unsaved Notepad tab. Finish if that completes the request. "
                      "Write only if the user requested content.")
            status(result)
            self.steps.append(result)
            self.last_action = self.sequence
            return {"status":"verified","instruction":result}
        if name in ("open_editor", "create_file"):
            editor = action.get("editor")
            if (name=="open_editor" and editor=="vscode" and
                    any(kind=="open_app" and value in ("visual studio code","vs code") for kind,value in self.opened_apps)):
                return self.skipped(name,"VS Code already launched. Use create_file with editor=vscode to open the draft.")
            if name == "create_file" and "value" not in action:
                return self.skipped(name, "Supply complete file contents in value, including all requested code.")
            if name == "create_file" and action["filename"].casefold() in self.created:
                return self.skipped(name, "That file is already saved. Choose done if the editor shows it, wait if loading, or ask if blocked.")
            info = drafts.review(action)
            self.prevent_repeat(view, dict(action, value=action.get("filename") or action["editor"]))
            await self.authorize(self.policy.rule("files"), info)
            result = await windows_call(drafts.execute, action, True, self.check)
            if name=="create_file" and action["filename"].lower().endswith(".py"):
                self.session.last_python_draft = (action["filename"],action["value"])
            self.check()
            status(result)
            if action.get("editor"):
                expected = action.get("filename") or drafts.EDITORS[action["editor"]]
                until = time.monotonic()+.85
                while time.monotonic()<until:
                    current = controls.foreground()
                    if current and expected.casefold() in controls.win32gui.GetWindowText(current).casefold():
                        break
                    await asyncio.sleep(.08)
                    self.check()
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
        if name=="navigate" and not controls.is_chrome(view.window):
            return self.skipped(name, "No active Chrome browser window.")
        if name != "chrome":
            if local and (controls.foreground()!=view.window or not controls.is_chrome(view.window)):
                return self.skipped(name,"Focus changed during combined input.")
            try:
                info, focus = controls.target_details(view, action, self.session.ui_pid)
            except controls.Changed as error:
                return self.skipped(name,error)
        else:
            await self.authorize(self.policy.rule("windows"),
                                 {"title":"Open Chrome","handle":view.window,"detail":"Open a regular blank tab"})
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
                    reversal = self.reversal_guard(prior, view, action)
                    if reversal:
                        return self.skipped(name, reversal, retry=False)
                    if chosen and not self.same_click_target(view,chosen,prior):
                        if chosen["role"]=="Hyperlink":
                            self.missed_links.append((view.window,view.title,chosen["label"]))
                        actual = prior.label[:85] if prior else "no identified control"
                        return self.skipped(name,f"Requested {chosen['label']!r}, found {actual!r} instead. Check for a dialog or moved target.")
                    if prior and prior.role=="Hyperlink":
                        mismatch = self.topic_guard(prior.label,prior.href)
                        if mismatch and not exploring:
                            self.missed_links.append((view.window,view.title,prior.label[:85]))
                            return self.skipped(name,mismatch,retry=False)
                    if expected_target and prior!=expected_target:
                        return self.skipped(name,"The target field changed.")
                    if (prior and re.search(r"\b(?:thumbnail|preview|seek)\b.*\d+:[0-5]\d",prior.label,re.I)
                            and re.search(r"\b(?:seek|skip|jump|forward|rewind|go to)\b",self.command or self.spoken,re.I)):
                        return self.skipped(name,"This is a time preview. Use seek with the requested absolute timestamp "
                                            "and a point on this timeline; the tool checks the time before clicking.")
                    correction = self.playback.guard(view,prior,action)
                    if correction:
                        self.playback.conflicts += 1
                        if self.playback.conflicts >= 2:
                            self.finish("I left the current player settings unchanged. I couldn't verify any remaining steps.","interrupted")
                            return {"status":"ended","report":self.report}
                        self.steps.append(correction+" Verify title and remaining goals. Use done if complete or ask if uncertain.")
                        emit("timing",text="Playback · "+correction)
                        return {"status":"observed","instruction":self.steps[-1]}
                    if (prior and self.last_click and view.window==self.last_click["window"]
                            and self.last_control == prior and prior.rid and prior.label
                            and self.last_click.get("gesture")==self.click_gesture(action)):
                        raise controls.Repeated("The same control was already clicked once.")
                native = not expected_target and await asyncio.wait_for(windows_call(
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
                    if target and target.role=="Hyperlink" and target!=prior:
                        mismatch = self.topic_guard(target.label,target.href)
                        if mismatch and not exploring:
                            return self.skipped(name,mismatch,retry=False)
                    if expected_target and target!=expected_target:
                        return self.skipped(name,"The target field moved.")
                    restriction = self.playback.guard(view,target,action)
                    if restriction:
                        raise controls.Changed(restriction)
                    same_tile = bool(target and prior and target.picker and prior.picker==target.picker and
                                     target.label and target.label==prior.label and target.page==prior.page and
                                     permissions.origin(target.page) and target.role=="Button" and prior.role in ("Image","Text"))
                    same_control = bool(target and prior and target != prior
                                        and target.rid and target.rid == prior.rid
                                        and target.role == prior.role and target.page == prior.page)
                    if same_control:
                        target, prior = prior, prior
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
                    self.rejected_count += 1
                    self.retry_click = point[-2:]
                    if self.rejected_count >= 2:
                        self.needs_survey = True
                        if controls.is_chrome(view.window):
                            return self.skipped(name,"Same point was rejected twice. For Pause, Play, Mute or "
                                            "Unmute use player_button. For a time use seek. Otherwise move to "
                                            "reveal the controls or ask.")
                        return self.skipped(name,"Same point was rejected twice. Click a clearly different "
                                            "visible control or use a keyboard shortcut.")
                else:
                    self.rejected_count = 0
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
            if name=="shortcut":
                keys = controls.chord(action["value"])
                label = (await windows_call(controls.focused_button_label,view.window)
                         if "space" in keys or "enter" in keys else "")
                rule = self.policy.gesture(action,labels=label,explorer=controls.explorer_window(view.window))
            if name=="drag":
                drop = view.end_point(action)
                drop_owner = controls.root_at(drop)
                drop_label = await windows_call(controls.pointer_labels,drop)
                rule = self.policy.gesture(action,labels=drop_label)
            if name == "click":
                if target and target.role == "Button" and target.label.strip().lower().startswith(("send","search")):
                    field = await windows_call(browser.keyboard_target, view.window)
                rule = self.policy.click(target, view.window, field, entry)
                if getattr(self.session,"deletion_only",False):
                    label = target.label if target and target.label else await windows_call(controls.pointer_labels,view.point(action))
                    destination = (target.href or target.page) if target else ""
                    # Some scoped search edits inherit the label of a filter chip.
                    # Only focus of the actual edit qualifies, never the remove button.
                    if (target and target.role in ("Edit","ComboBox") and target.rid
                            and re.search(r"\bfilter\b",label,re.I) and permissions.SEARCH.search(label)
                            and controls.simple_click(action)):
                        label = re.sub(r"\bremove\b(?=.{0,80}\bfilter\b)","",label,flags=re.I)
                    rule = self.policy.visible_click(label,destination,action["reason"],rule)
                elif target:
                    rule = self.policy.pointer(rule,target.label,target.href or target.page,action["reason"],target.page)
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
                if link_template and (not field or not field[1] or field[3] or field[0]=="Browser address bar"
                                      or not permissions.origin(field[2])):
                    return self.skipped(name,"Focus an empty message field on the intended site before inserting the saved link.")
                if expected_field and field!=expected_field:
                    return self.skipped(name,"The intended field changed.")
                from_search = bool(opener and name == "type" and field and not field[3] and
                                   opener == (view.window, permissions.origin(field[2]), field[1]))
                rule = self.policy.keyboard(action, view.window, field, entry, opened_search=from_search)
                if field:
                    info["detail"] = "Focused field: " + field[0] + "\n" + info["detail"]
                    if name == "enter" and field[1] == self.last_field_id and field[-1] == self.last_literal:
                        info["detail"] += "\nSubmit: " + self.last_literal
                if name == "type" and action["value"] == self.last_literal:
                    return self.skipped(name, "The text was already typed. Verify the field and continue without retyping it.")
                if name == "type" and rule.key!="search" and ((self.awaiting_reply and action.get("evidence")) or
                        (self.last_field is not None and field and
                         self.last_field_host == permissions.origin(field[2]) and
                         (self.last_field == (view.window, field[0]) or field[1] == self.last_field_id)
                         and action["value"] not in (self.command or self.spoken))):
                    try:
                        quote = await self.confirm_source(action, view)
                    except controls.Changed as error:
                        return self.skipped(name, error)
                    info["detail"] = "Visible excerpt: " + quote + "\n" + info["detail"]
            if name=="enter" and not field and (not rule or rule.mode!="block"):
                label = await windows_call(controls.focused_button_label,view.window)
                if permissions.DELETION.search(label+" "+action["reason"]):
                    rule = permissions.Rule("other","ask","Possible deletion · "+label[:80])
            if name == "navigate":
                rule = self.policy.navigation(action["value"])
                info["detail"] = await self.browser_feedback() + "\n" + info["detail"]
            self.prevent_repeat(view, action)
            await self.authorize(rule or self.policy.rule("other"), info)
            approved = True
        self.check()
        source_tab = self.source_tab() if name=="click" else None
        if not native and name != "chrome":
            current = await asyncio.to_thread(controls.capture, 0, self.session.ui_pid)
            self.check()
            try:
                if name=="drag" and (controls.root_at(drop)!=drop_owner or
                        await windows_call(controls.pointer_labels,drop)!=drop_label):
                    raise controls.Changed("The drop destination changed.")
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
            try:
                if self.voice and name in ("click","drag","type","enter","navigate","shortcut","chrome"):
                    self.voice_committed = True
                if expected_field or (link_template and field):
                    bound = expected_field or field
                    await windows_call(controls.dispatch, action, view, approved, self.check,
                                       lambda: browser.keyboard_target(view.window)==bound)
                elif live_control:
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
            self.last_field_host = permissions.origin(field[2]) if field else None
            self.last_literal = action["value"]
        elif name in ("enter","click") and rule and rule.key=="send":
            self.awaiting_reply = True
        elif name in ("navigate","chrome","shortcut","drag"):
            if name=="shortcut" and self.candidate and controls.chord(action["value"]) in (
                    ("alt","left"),("browserback",),("esc",),("ctrl","shift","tab"),("ctrl","tab"),("alt","tab")):
                self.candidate["returning"] = True
            if name=="shortcut" and ("enter" in controls.chord(action["value"])):
                self.awaiting_reply = True
            else:
                self.awaiting_reply = False
            if name=="shortcut" and not controls.repeat_sensitive(action["value"]):
                self.input_epoch += 1
        detail = name
        if name=="click" and action.get("value"):
            detail = action["value"]+" click"
        if name in controls.POINT:
            detail += f" at {action['x']},{action['y']}"
        if name=="drag":
            detail += f" to {action['x2']},{action['y2']} with {action['value']}"
        if name in ("navigate", "shortcut", "scroll", "type"):
            detail += " " + (link_template or action.get("value", ""))[:300]
        if action.get("modifiers"):
            detail += " holding "+action["modifiers"]
        if action.get("repeat",1)>1:
            detail += f" x{action['repeat']}"
        self.steps.append(f"Attempted {detail} on VIEW {view.number}. Verify the new screen.")
        if name=="click":
            if controls.simple_click(action):
                self.playback.record(view,target)
            self.last_control = target
            label = (target.label or "")[:85] if target else ""
            if exploring or (target and target.role in ("Hyperlink","ListItem") and controls.simple_click(action)):
                self.note_candidate(view,label or (chosen or {}).get("label") or "Selected item",exploring,source_tab)
            self.last_click = dict(window=view.window, frame=view.number, x=action["x"], y=action["y"],
                                   role=target.role if target else "area", label=label,simple=controls.simple_click(action),gesture=self.click_gesture(action))
            if label and re.search(r"\b(profile|my posts|my account|your posts)\b",label,re.I):
                self.profile_seen = True
            if label:
                self.steps[-1] += " Target: " + json.dumps(label,ensure_ascii=False)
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
        if name == "click" and controls.simple_click(action) and not expected_target and (not live_control or search_opener) and controls.is_chrome(view.window):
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
        browser_action = name in ("chrome","navigate") or (
            name=="shortcut" and action["value"] in ("ctrl+shift+n","ctrl+n","ctrl+t")
            and controls.is_chrome(view.window))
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
        if name=="navigate" or (name=="click" and target and target.role=="Hyperlink"):
            self.undo = ("back", view.window)
        elif name=="chrome":
            self.undo = ("close_tab", None)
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
            view,hints = await self.observe_with_hints()
            # Skip ads and popup dismissals locally without spending a model call.
            if self.dismiss_candidates and not self.reviewing and self.dismiss_count < 8:
                key, row = self.dismiss_candidates[0]
                self.dismiss_tried.add(key)
                self.dismiss_count += 1
                emit("timing", text=f"Auto-skip · {row.get('label','')[:50]}")
                status(f"Dismissing {row.get('label','ad')}…")
                action = dict(action="click", x=row["x"], y=row["y"], target_id=row["id"],
                              frame=view.number, value="",
                              reason="Dismiss the visible advertisement or popup automatically.")
                result = await self.step(action)
                if result.get("status") == "ended" or not self.running:
                    break
                if result.get("status") in ("attempted", "observed", "verified"):
                    continue
            observation = {"frame": view.number, "foreground": view.title}
            if self.before:
                if self.retry_click and not self.reading and not self.inventory and self.before.number!=view.number:
                    observation["previous_image"] = self.before.encoded()
                observation["evaluation"] = self.evaluate(view)
            observation.update(self.context())
            observation.update(hints)
            if self.needs_survey and "input_surface" not in observation and "allowed_actions" not in observation:
                observation["allowed_actions"] = ["click","move","drag","shortcut","inspect","find_text","scroll","wait","ask","player_button","seek","minimize","close_tab"]
                observation["instruction"] = ("The last two proposals issued no input. Pick a DIFFERENT "
                                              "control or inspect the page. Ask if you cannot verify progress.")
            self.progress.hints(observation)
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
        started = time.monotonic()
        try:
            rename = drafts.RENAME.fullmatch(self.command.strip()) if not self.voice else None
            if rename and getattr(self.session,"last_python_draft",None):
                await self.rename_variable(*rename.groups())
                return
            folder = FOLDER_REQUEST.fullmatch(self.command.strip()) if not self.voice else None
            if folder:
                try:
                    self.finish(await self.launch("open_folder",folder[1].lower()))
                    return
                except controls.Changed as error:
                    self.steps.append(str(error))
                    self.progress.unavailable.add("open_folder")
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
                            if self.speech_ended and self.spoken.strip() and self.session.config.get("text"):
                                self.command = self.spoken
                                self.voice = False
                                self.steps.append("Voice connection ended. Continue from the current screen. "
                                                  "Check the last action before sending input. Do not replay it.")
                                self.frames.clear()
                                status(f"{error}. Continuing from the last screen using the transcript.")
                                recovery = self.session.config["text"][0]
                                emit("model",name=recovery,fallback=True)
                                try:
                                    await self.text_loop(recovery)
                                except models.Unavailable:
                                    raise Refused("Live and text recovery were unavailable. Check the last action.") from None
                                return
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
                        self.spoken = self.clean_request = ""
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
                emit("timing",text=f"{mode.title()} · {self.decisions} model decisions · {time.monotonic()-started:.1f}s total")
                self.session.remember(self)
                self.session.current = None
                emit("idle")


class Session:
    def __init__(self):
        self.current = self.job = self.pending = self.mic = None
        self.memory = deque(maxlen=6)
        self.live = models.LiveConnection()
        self.config = None
        self.policy = permissions.Policy()
        self.deletion_only = False
        self.mute_replies = False
        self.last_python_draft = None
        self.ui_pid = int(sys.argv[1])

    def remember(self, task):
        request = task.command or task.spoken
        goal = task.goal()
        if task.voice and task.clean_request:
            if goal==request.strip():
                goal = task.clean_request
            request = task.clean_request
        if task.outcome=="background":
            return
        if task.outcome=="refused":
            self.memory.clear()
            self.live.clear()
            return
        if not request or (task.voice and task.outcome=="interrupted" and not task.voice_committed and not task.steps):
            return
        completed = task.outcome=="completed"
        self.memory.append({"request":request[:1800],"goal":goal[:1800],
                            "status":task.outcome,"completed":completed,
                            "undo":getattr(task,"undo",None),
                            "expires":time.monotonic()+(60 if completed else 240),
                            "recent_steps":[] if completed else [s[:240] for s in task.steps
                                if not s.startswith("Found requested media IDs.")][-3:],
                            "result":task.report[:400]})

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
        now = time.monotonic()
        self.memory = deque((m for m in self.memory if m.get("expires",now+1)>now),maxlen=6)
        if audio is None:
            self.live.clear()
            if self.mic:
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

    async def perform_undo(self, undo):
        kind, _window = undo
        try:
            if kind == "back":
                message = await windows_call(controls.undo_browser_back)
            else:
                message = await windows_call(controls.undo_close_tab)
            emit("result", text=message)
        except (Refused, OSError) as error:
            emit("result", text="Stopped. " + str(error))
        finally:
            if self.memory and self.memory[-1].get("undo") == undo:
                self.memory.pop()
            emit("idle")

    def disable_voice(self, notify=True):
        self.live.clear()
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
            if UNDO.fullmatch(text):
                current = self.current
                undo = (getattr(current,"undo",None) if current else None)
                if not undo and self.memory:
                    undo = self.memory[-1].get("undo")
                self.cancel(keep=True)
                if undo:
                    emit("busy", voice=False)
                    self.job = asyncio.create_task(self.perform_undo(undo))
                else:
                    status("Nothing to undo.")
                    emit("idle")
            elif STOP.fullmatch(text):
                self.handle({"op": "stop"})
            elif 1 <= len(text) <= 3000:
                self.begin(text)
            else:
                raise Refused("Enter a command up to 3,000 characters.")
        elif op == "mute_replies":
            self.live.clear()
            self.mute_replies = data.get("on") is True
            if self.mute_replies and self.mic:
                self.mic.silence_output()
        elif op == "mic":
            if data.get("on") and not self.mic:
                try:
                    self.mic = models.Voice(asyncio.get_running_loop(), self.speech, status)
                    self.mic.set_manual(data.get("manual") is True)
                    self.mic.available = self.voice_ready
                    self.mic.busy = lambda: self.current is not None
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
                self.live.clear()
                self.memory.clear()
                self.last_python_draft = None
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
