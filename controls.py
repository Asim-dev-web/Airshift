"""Screen observations and the only path from model requests to Windows input."""
import base64
import ctypes
import io
from contextlib import ExitStack
from functools import cached_property
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pyautogui
import win32api
import win32con
import win32gui
import win32process
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat
from pywinauto import Desktop

# Resolve keys against the installed Windows backend, including punctuation
# and media keys. An action is a chord, never a script or a series of macros.
KEY_ALIASES = {"control":"ctrl","windows":"win","super":"win","return":"enter",
               "escape":"esc","del":"delete","plus":"+","minus":"-","spacebar":"space",
               "pgup":"pageup","pgdn":"pagedown","arrowup":"up","arrowdown":"down",
               "arrowleft":"left","arrowright":"right","ins":"insert","bksp":"backspace"}
MODIFIERS = frozenset(k+s for k in ("ctrl","alt","shift","win") for s in ("","left","right"))
ACTIONS = {
    "rename_variable": "Rename an explicitly requested Python variable in the last Airshift draft. Put old and new names separated by one space in value.",
    "open_folder": "Open a Windows folder in File Explorer. Use downloads, desktop, documents, pictures, music, videos, or explorer in value.",
    "open_app": "Open an installed app by its exact Windows Start menu name.",
    "taskbar_click": "Click a visible Windows taskbar app or Start button at x,y.",
    "close_tab": "Close the active regular or private Chrome tab once when requested.",
    "minimize": "Minimize the active application window when requested.",
    "player_button": "Activate one visible playback button by name. Use pause, play, mute or unmute in value.",
    "seek": "Seek using a timestamped hover preview. Supply x,y on the timeline and absolute target time in value as H:MM:SS.",
    "maximize": "Maximize the active window. No coordinates.",
    "chrome": "Launch Chrome with a blank tab. Takes no URL or parameters.",
    "remember_link": "Save the current Chrome page URL for this task. Empty value. Use the returned token in type or fill on another site.",
    "shortcut": "Press one Windows PyAutoGUI key or chord in the focused app, e.g. tab, f2, ctrl+c, ctrl+shift+p, win+e, alt+tab. Optional repeat and duration_ms. F8 stops Airshift.",
    "navigate": "Load one full HTTPS URL from value in the active Chrome tab.",
    "open_editor": "Launch a blank editor. Set editor to vscode or notepad.",
    "write_note": "Open a new unsaved Notepad tab. Empty value leaves it blank. Otherwise write literal text. No filename.",
    "find_media": "Search Desktop, Downloads and Videos for a requested local video. Put only the series or title in value. Include desktop in the request to search the desktop again.",
    "play_media": "Open one matching video in VLC. value is a returned ID and optional ISO audio preference, e.g. M3 eng.",
    "create_file": "Save a new text or source file in Documents/Airshift Drafts. Set filename and full contents in value. Optional editor: vscode or notepad.",
    "move": "Move pointer to normalized x,y in the visible primary screen.",
    "click": "At x,y use empty value for left, double, triple, right or middle. Optional modifiers, repeat or duration_ms for a hold.",
    "drag": "Drag from x,y to x2,y2. Value left (default), middle or right. Optional modifiers and duration_ms.",
    "fill": "In Chrome focus an empty visible search or chat field at x,y and type value without submitting.",
    "search": "In Chrome click an empty visible search field at x,y, type value and submit with Enter if unchanged. For live suggestions use click then type separately.",
    "scroll": "Wheel at x,y. Use up, down, left or right. Optional repeat in wheel notches and modifiers.",
    "inspect": "Read ordered links and nearby numbers from the active browser page.",
    "find_text": "Find and scroll directly to a short label, heading or term in the active Chrome page. Put text in value.",
    "reveal": "Scroll to a link. Put its exact reference from the latest inventory in value.",
    "follow": "Move to and click a link. Put its exact reference from the latest inventory in value.",
    "type": "Insert literal single-line value in the focused control. No shortcuts.",
    "enter": "Press Enter in the focused window.",
    "wait": "Wait for loading or an animation to settle.",
    "done": "Finish with a concise answer or verified result in reason.",
    "ask": "Pause for missing information or when stuck. Put question in reason.",
}
REVIEW = frozenset(("navigate", "click", "type", "enter", "scroll", "shortcut", "drag"))
POINT = frozenset(("click", "move", "scroll","drag"))
APPROVED_KEYS = frozenset(("action", "reason", "value", "x", "y", "frame", "editor", "filename", "evidence",
                           "x2","y2","repeat","duration_ms","modifiers","relative"))
USER = ctypes.windll.user32
USER.GetForegroundWindow.restype = ctypes.c_void_p
FONT = ImageFont.truetype("segoeuib.ttf", 16)


class Refused(Exception):
    """The request cannot safely be dispatched."""


class Changed(Refused):
    """Discard the current grant and look again before retrying."""


class Repeated(Refused):
    """The previous input may already have taken effect."""


def chord(value, *, modifiers=False):
    text = "space" if value==" " else value.lower().replace(" ","")
    if text=="+":
        text = "plus"
    elif text.endswith("++"):
        text = text[:-1]+"plus"
    keys = tuple(KEY_ALIASES.get(k,k) for k in text.split("+"))
    if (not 1<=len(keys)<=10 or len(set(keys))!=len(keys)
            or any(not k or not pyautogui.isValidKey(k) or
                   pyautogui.platformModule.keyboardMapping.get(k)==-1 for k in keys)):
        raise Changed("Use one valid Windows key or chord such as ctrl+shift+p. Send separate actions for a sequence.")
    if modifiers and any(k not in MODIFIERS for k in keys):
        raise Changed("Use only ctrl, shift, alt or win as mouse modifiers.")
    if keys==("f8",):
        raise Changed("F8 is Airshift's stop key.")
    return keys


def repeat_sensitive(value):
    keys = chord(value)
    return (bool(set(keys) & {"delete","backspace","enter"})
            or ("f4" in keys and len(keys)>1)
            or (len(keys)>1 and bool(set(keys) & {"w","v","x","insert"})))


def system_chord(action):
    if action.get("action")!="shortcut":
        return False
    keys = chord(action["value"])
    return (any(k in ("win","winleft","winright") for k in keys)
            or keys in (("alt","tab"),("alt","shift","tab"),("ctrl","esc")))


def explorer_window(handle):
    try:
        return win32gui.GetClassName(handle) in ("CabinetWClass","ExploreWClass","Progman","WorkerW")
    except win32gui.error:
        return False


def gesture_options(action):
    name = action["action"]
    mods = action.get("modifiers","")
    repeat = action.get("repeat",1)
    duration = action.get("duration_ms",0)
    relative = action.get("relative",False)
    if (type(repeat) is not int or not 1<=repeat<=100 or type(duration) is not int
            or not 0<=duration<=5000 or repeat*duration>5000 or type(relative) is not bool):
        raise Changed("Use 1-100 repetitions and up to 5000 ms total hold time.")
    if not isinstance(mods,str) or (mods and name not in POINT | {"taskbar_click"}) or (relative and name not in POINT):
        raise Changed("Mouse modifiers and relative coordinates apply only to pointer actions.")
    if repeat!=1 and name not in ("shortcut","click","scroll","taskbar_click"):
        raise Changed("Only keys, clicks and wheel actions support repeat.")
    if duration and name not in ("move","click","drag","shortcut","taskbar_click"):
        raise Changed("Hold time applies only to keys, clicks and pointer motion.")
    if mods:
        action = dict(action,modifiers="+".join(chord(mods,modifiers=True)))
    return action


def checked(action):
    if not isinstance(action, dict) or set(action) - APPROVED_KEYS:
        raise Refused("Unrecognized command fields.")
    name = action.get("action")
    if not isinstance(name, str) or name not in ACTIONS:
        raise Refused("Unsupported action.")
    if type(action.get("frame")) is not int:
        raise Refused("Missing screen number.")
    reason = action.get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1200:
        raise Refused("Missing or oversized explanation.")
    value = action.get("value", "")
    quote = action.get("evidence", "")
    if not isinstance(quote, str) or len(quote) > 300 or (quote and not quote.isprintable()):
        raise Refused("Invalid source excerpt.")
    mods = action.get("modifiers","")
    if isinstance(mods,str) and mods:
        mods = mods.strip().lower()
        if mods in ("","none","null","no modifiers"):
            action = dict(action,modifiers="")
        elif name=="scroll" and mods in ("up","down","left","right") and value in ("",mods):
            action = dict(action,value=mods,modifiers="")
            value = mods
        elif name=="shortcut" and value:
            held = chord(mods,modifiers=True)
            keys = chord(value)
            value = "+".join(dict.fromkeys(held+keys))
            action = dict(action,value=value,modifiers="")
    draft = name == "create_file"
    if not isinstance(value, str) or len(value) > (10000 if draft else 1500):
        raise Refused("Invalid value.")
    note = name == "write_note"
    if draft or note:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        action = dict(action, value=value)
    if any(not ch.isprintable() and not ((draft or note) and ch in "\t\n") for ch in value):
        raise Refused("Hidden characters and multiline input are blocked.")
    if note and not value.strip() and action.get("editor","") in ("","notepad"):
        # A blank note and launching Notepad use the same verified, unsaved tab.
        action = dict(action,action="open_editor",editor="notepad",value="")
        name,value = "open_editor",""
    if name == "open_editor" or draft:
        if draft and (not isinstance(action.get("filename"), str) or not action["filename"]):
            raise Refused("A new file needs a filename.")
        if action.get("editor", "") not in ("notepad", "vscode", ""):
            raise Refused("Unsupported editor.")
        if name == "open_editor" and (not action.get("editor") or value):
            raise Refused("Specify the editor only.")
    elif action.get("editor"):
        raise Refused("Unexpected editor field.")
    if not draft and action.get("filename"):
        raise Refused("Unexpected filename.")
    action = gesture_options(action)
    if name == "scroll":
        # Models often send null coordinates for a wheel action. Treat them as omitted.
        action = {k:v for k,v in action.items() if not (k in ("x","y") and v is None)}
        if "x" not in action and "y" not in action:
            action = dict(action, x=630, y=620)
    if name in POINT or name in ("seek","taskbar_click","search","fill"):
        for axis in (("x","y","x2","y2") if name=="drag" else ("x","y")):
            low = -1000 if action.get("relative") else 0
            if type(action.get(axis)) is not int or not low <= action[axis] <= 1000:
                raise Refused("Invalid screen location.")
    if name=="drag":
        button = value.strip().lower() or "left"
        if button not in ("left","right","middle"):
            raise Changed("Specify a left, middle or right drag.")
        action = dict(action,value=button)
    if name in ("click","taskbar_click"):
        button = value.strip().lower().replace("_"," ").replace("-"," ")
        if button in ("left","single","click","left click","single click"):
            button = ""
        elif button in ("right click","double click","middle click","triple click"):
            button = button.split()[0]
        if button not in ("","double","triple","right","middle"):
            raise Changed('No click issued. Use left, double, triple, middle or right.')
        if button in ("double","triple") and action.get("duration_ms",0)*(2 if button=="double" else 3)>5000:
            raise Changed("Use up to 5000 ms total hold time.")
        if button in ("double","triple") and action.get("repeat",1)>1:
            raise Changed("Use either double/triple or repeat for a click count.")
        if value!=button:
            action = dict(action,value=button)
    if name=="remember_link" and value:
        raise Changed("Use remember_link with an empty value on the source page. Chrome supplies the address.")
    if name in ("search","fill") and (not value.strip() or len(value)>500):
        raise Refused("Use a short search query.")
    if name=="rename_variable" and not re.fullmatch(r"[A-Za-z_]\w* [A-Za-z_]\w*",value):
        raise Refused("Provide the old and new variable names.")
    if name == "find_text" and (not value.strip() or len(value)>90):
        raise Refused("Use one short label to locate on the page.")
    if name == "scroll" and value not in ("down", "up","left","right"):
        raise Refused("Unknown scroll direction.")
    if name in ("type","find_media","play_media") and not value.strip():
        raise Refused("Missing text.")
    if name == "shortcut":
        keys = chord(value)
        if action.get("repeat",1)>1 and set(keys)&{"enter","delete","backspace"}:
            raise Changed("Send a single editing or submission action and verify its effect.")
        action = dict(action,value="+".join("plus" if key=="+" else key for key in keys))
    if name=="player_button" and value.lower() not in ("pause","play","mute","unmute"):
        raise Changed("Use a visible playback control instead.")
    if name=="open_folder" and value.lower() not in ("downloads","desktop","documents","pictures","music","videos","explorer"):
        raise Changed("Open File Explorer and navigate to that folder visually.")
    if name=="open_app" and (not value.strip() or len(value)>100):
        raise Refused("Provide the installed app's display name.")
    if name=="seek" and not re.fullmatch(r"\d{1,2}:[0-5]\d:[0-5]\d",value):
        raise Refused("Supply playback time in H:MM:SS.")
    if name in ("chrome", "maximize","minimize","close_tab") and value:
        raise Refused("This action accepts no parameters.")
    if name == "navigate":
        try:
            url = urlsplit(value)
            host = url.hostname or ""
            valid = (value.startswith("https://") and value.isascii()
                     and re.fullmatch(r"[A-Za-z0-9.-]+", url.netloc)
                     and "." in host and not host.endswith((".local", ".internal"))
                     and not any(c in value for c in ' "\\<>'))
        except ValueError:
            valid = False
        if not valid:
            raise Refused("Use a standard HTTPS website address.")
    return action


def window_pid(handle):
    return win32process.GetWindowThreadProcessId(handle)[1]


def root_at(point):
    root = win32gui.GetAncestor(win32gui.WindowFromPoint(point), win32con.GA_ROOT)
    # Classic Windows context menus receive the click while their owner keeps
    # foreground focus. Don't try to activate the popup and dismiss the menu.
    if root:
        try:
            if win32gui.GetClassName(root)=="#32768":
                owner = win32gui.GetWindow(root,win32con.GW_OWNER)
                if (owner and owner==foreground() and window_pid(root)==window_pid(owner)
                        and win32gui.IsWindowVisible(root)):
                    return owner
        except win32gui.error:
            return 0
    return root


def foreground():
    return USER.GetForegroundWindow() or 0


def restricted_surface(handle):
    """Describe why a direct action is unavailable, without sending input."""
    if not handle or not win32gui.IsWindow(handle):
        return ""
    try:
        kind = win32gui.GetClassName(handle)
    except win32gui.error:
        return ""
    if kind in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW"):
        return "terminal"
    if kind in ("Progman", "WorkerW"):
        return "desktop"
    if kind in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        return "taskbar"
    return ""


def panel_active(pid):
    handle = foreground()
    return bool(handle and win32gui.IsWindow(handle) and window_pid(handle) == pid)


def jpeg(image, quality=83):
    data = io.BytesIO()
    image.save(data, format="JPEG", quality=quality)
    return base64.b64encode(data.getvalue()).decode("ascii")


def visible_area(image, point):
    x, y = point
    return image.crop((x - 95, y - 46, x + 95, y + 46))


def difference(a, b):
    if a.size != b.size:
        return 255
    return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)


@dataclass
class Screen:
    number: int
    window: int
    title: str
    image: Image.Image
    size: tuple
    captured: float
    cursor: tuple | None = None

    def absolute(self,action):
        if not action.get("relative"):
            return action
        if self.cursor is None or tuple(pyautogui.position())!=self.cursor:
            raise Changed("The pointer moved since this view. Use fresh absolute coordinates.")
        out = dict(action,relative=False)
        for axis,base,extent in zip(("x","y"),self.cursor,self.size):
            for k in ([axis,axis+"2"] if action["action"]=="drag" else [axis]):
                out[k] = round(1000*base/(extent-1))+action[k]
                if not 0<=out[k]<=1000:
                    raise Changed("Relative move goes outside the displayed screen.")
        return out

    def cursor_hint(self):
        if self.cursor is None:
            return None
        return [round(1000*c/(length-1)) for c,length in zip(self.cursor,self.size)]

    def end_point(self,action):
        return self.point({"x":action["x2"],"y":action["y2"]})

    def point(self, action):
        return tuple(round((length - 1) * action[k] / 1000)
                     for k, length in zip(("x", "y"), self.size))

    def encoded(self):
        return self._jpeg

    @cached_property
    def _jpeg(self):
        image = self.image.copy()
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 105, 23), fill="#191430")
        draw.text((5, 0), f"VIEW {self.number}", font=FONT, fill="#ffffff")
        return jpeg(image,quality=82)

    def location(self, point):
        return tuple(round(p * extent / screen)
                     for p, extent, screen in zip(point, self.image.size, self.size))


def taskbar_handle(point):
    handle = root_at(point)
    if handle and restricted_surface(handle)=="taskbar":
        path = executable_path(handle)
        if path == Path(os.environ["SystemRoot"]) / "explorer.exe":
            return handle
    return None


def activate_window(handle):
    """Bring a visible window forward, including when Windows blocks SetForegroundWindow."""
    try:
        win32gui.ShowWindow(handle, win32con.SW_RESTORE)
    except win32gui.error:
        pass
    try:
        win32gui.SetForegroundWindow(handle)
    except (win32gui.error,OSError):
        pass
    if foreground()==handle:
        return True
    # Windows only allows a foreground change from the current input owner.
    # A short Alt tap releases that lock without sending text to any field.
    try:
        win32api.keybd_event(win32con.VK_MENU,0,0,0)
        win32api.keybd_event(win32con.VK_MENU,0,win32con.KEYEVENTF_KEYUP,0)
        win32gui.SetForegroundWindow(handle)
    except (win32gui.error,OSError,win32api.error):
        pass
    if foreground()==handle:
        return True
    try:
        USER.SwitchToThisWindow(handle, True)
    except Exception:
        pass
    return foreground()==handle


def focus_visible_window(view,point,handle,ui_pid,check):
    """Bring the observed window forward and leave the click for the next view."""
    check()
    if (not handle or not win32gui.IsWindowVisible(handle) or win32gui.IsIconic(handle)
            or window_pid(handle)==ui_pid
            or root_at(point)!=handle or input_held()):
        raise Changed("The visible window changed or cannot be activated.")
    current = capture(0,ui_pid)
    # Hover highlights, tooltips and animations change a few pixels under the
    # pointer. Only a real window change prevents activation; the next view is
    # re-read anyway before any click is sent.
    if (current.size!=view.size or root_at(point)!=handle or difference(
            visible_area(view.image,view.location(point)),
            visible_area(current.image,current.location(point)))>18):
        raise Changed("The area changed before switching windows.")
    check()
    return activate_window(handle)


def focused_button_label(handle):
    """Only inspect action controls. Do not read focused text or passwords."""
    try:
        from pywinauto.uia_defines import IUIA
        node = IUIA().iuia.GetFocusedElement()
        if (foreground()==handle and not node.CurrentIsPassword
                and node.CurrentControlType in (50000,50011,50005)):
            return (node.CurrentName or "")[:160]
    except Exception:
        pass
    return ""


def pointer_labels(point):
    """Read nearby accessible names for deletion detection in any app."""
    try:
        node = Desktop(backend="uia").from_point(*point)
        labels = []
        for _ in range(5):
            if not node or node.element_info.control_type=="Document":
                break
            labels.append(node.element_info.name or "")
            if node.element_info.control_type=="Window":
                break
            node = node.parent()
        return " ".join(labels)
    except Exception:
        return ""


def visible_app_controls(handle,check,deadline=None):
    """Small accessibility snapshot for native apps, without reading field values."""
    from collections import deque

    if foreground()!=handle:
        return []
    queue = deque([Desktop(backend="uia").window(handle=handle).wrapper_object()])
    width,height = pyautogui.size()
    rows = []
    for _ in range(220):
        if not queue or len(rows)>=40 or (deadline and time.monotonic() >= deadline):
            break
        check()
        node = queue.popleft()
        if not node.is_visible():
            continue
        info = node.element_info
        role = info.control_type
        if role in ("Button","MenuItem","ListItem","TreeItem","TabItem","Edit","CheckBox","DataItem","ComboBox","Hyperlink"):
            label = "" if info.element.CurrentIsPassword else info.name
            if label:
                x,y = node.rectangle().mid_point()
                if 0<=x<width and 0<=y<height and root_at((x,y))==handle:
                    rows.append({"role":role,"label":label[:120],
                                 "x":round(1000*x/max(1,width-1)),"y":round(1000*y/max(1,height-1)),
                                 "focused":bool(info.element.CurrentHasKeyboardFocus)})
        if role not in ("Text","Image","Edit"):
            children = node.children()[:80]
            if role in ("List","DataGrid","Tree","Menu"):
                queue.extendleft(reversed(children))
            else:
                queue.extend(children)
    check()
    return rows if foreground()==handle else []


def simple_click(action):
    return (not action.get("value") and not action.get("modifiers")
            and action.get("repeat",1)==1 and not action.get("duration_ms"))


def taskbar_click(view, action, check, expected=None):
    point = view.point(action)
    handle = taskbar_handle(point)
    if not handle or input_held():
        raise Changed("Choose a visible taskbar button.")
    node = Desktop(backend="uia").from_point(*point)
    for _ in range(5):
        if not node:
            break
        info = node.element_info
        if (info.control_type in ("Button","ListItem","MenuItem") and info.name.strip()
                and node.is_visible() and node.is_enabled() and info.process_id==window_pid(handle)):
            identity = (handle,tuple(info.element.GetRuntimeId()),info.name.strip())
            if not identity[1] or (expected and expected!=identity):
                raise Changed("The taskbar button changed.")
            check()
            if expected:
                if taskbar_handle(point)!=handle or input_held() or tuple(pyautogui.position())!=point:
                    raise Changed("The taskbar or pointer moved.")
                pointer_button(action,point,check)
            return identity
        if node.handle==handle and info.control_type in ("Window","Pane","ToolBar"):
            break
        node = node.parent()
    raise Changed("No actionable taskbar button at that point.")


SCREEN_LIMIT = (1920,1200)


def capture(number, ui_pid, *, no_target=False):
    handle = foreground() if not no_target else 0
    if handle and window_pid(handle)==ui_pid:
        handle = 0
    image = pyautogui.screenshot().convert("RGB")
    size = image.size
    if size != tuple(pyautogui.size()):
        raise Refused("Primary display scaling changed. Restart Airshift.")
    # Mask the app's visible panels even on systems without display affinity.
    draw = ImageDraw.Draw(image)
    def mask(hwnd, unused):
        if (window_pid(hwnd) == ui_pid and win32gui.IsWindowVisible(hwnd)
                and not win32gui.IsIconic(hwnd)):
            draw.rectangle(win32gui.GetWindowRect(hwnd), fill="#18152b")
        return True
    win32gui.EnumWindows(mask, None)
    image.thumbnail(SCREEN_LIMIT)
    title = win32gui.GetWindowText(handle)[:180] if handle else "Visible desktop · no active target"
    return Screen(number, handle, title, image, size, time.monotonic(), tuple(pyautogui.position()))


def chrome_path():
    for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.getenv(base):
            path = Path(os.environ[base]) / "Google/Chrome/Application/chrome.exe"
            if path.is_file():
                return str(path)
    raise Refused("Google Chrome was not found in a standard installation folder.")


def executable_path(handle):
    if not handle or not win32gui.IsWindow(handle):
        return None
    try:
        process = win32api.OpenProcess(0x1000, False, window_pid(handle))
        size = ctypes.c_ulong(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(process)), 0, path, ctypes.byref(size)):
            return None
        return Path(path.value)
    except (OSError, win32api.error):
        return None


def is_chrome(handle):
    """Check executable identity before trusting browser UI Automation properties."""
    try:
        return bool(handle and win32gui.IsWindow(handle) and win32gui.GetClassName(handle) == "Chrome_WidgetWin_1"
                    and executable_path(handle) == Path(chrome_path()))
    except (OSError, Refused, win32api.error):
        return False


def chrome_windows():
    handles = set()
    def collect(handle, _):
        if win32gui.IsWindowVisible(handle) and not win32gui.IsIconic(handle) and is_chrome(handle):
            handles.add(handle)
    win32gui.EnumWindows(collect,None)
    return handles


def tab_identity(handle):
    if not is_chrome(handle) or foreground()!=handle:
        raise Changed("The Chrome window changed.")
    tabs = Desktop(backend="uia").window(handle=handle).descendants(control_type="TabItem")
    for tab in tabs:
        if (tab.element_info.class_name=="Tab" and tab.is_visible()
                and tab.iface_selection_item.CurrentIsSelected):
            return tuple(tab.element_info.element.GetRuntimeId())
    raise Changed("Could not identify Chrome's selected tab.")


def window_action(view, name, check, original_tab):
    handle = view.window
    check()
    if (not handle or foreground()!=handle or win32gui.GetWindowText(handle)[:180]!=view.title
            or restricted_surface(handle) or input_held()):
        raise Changed("The active window changed before the window action.")
    if name=="minimize":
        if not win32gui.GetWindowLong(handle,win32con.GWL_STYLE) & win32con.WS_MINIMIZEBOX:
            raise Changed("The active window does not expose Minimize.")
        win32gui.ShowWindow(handle,win32con.SW_MINIMIZE)
        return "Windows confirmed minimization." if win32gui.IsIconic(handle) else "Minimize requested. Check the result."
    if not original_tab or tab_identity(handle)!=original_tab or foreground()!=handle:
        raise Changed("The selected tab changed before close.")
    check()
    pyautogui.hotkey("ctrl","w")
    for _ in range(8):
        time.sleep(.075)
        check()
        if not win32gui.IsWindow(handle):
            return "Closed the selected Chrome tab."
        if foreground()!=handle:
            break
        try:
            if tab_identity(handle)!=original_tab:
                return "Chrome switched away from the selected tab after Close."
        except Changed:
            break
    return "Sent Close to the selected Chrome tab once. Check for a save prompt or a tab change."


def maximize(screen, ui_pid, check):
    handle = screen.window
    if (not handle or foreground() != handle or window_pid(handle) == ui_pid
            or not win32gui.GetWindowLong(handle, win32con.GWL_STYLE) & win32con.WS_MAXIMIZEBOX):
        raise Refused("Focus a resizable application window first.")
    check()
    if not USER.IsZoomed(handle):
        USER.ShowWindowAsync(handle, win32con.SW_MAXIMIZE)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        check()
        if foreground() != handle:
            raise Refused("The active window changed while maximizing.")
        if USER.IsZoomed(handle):
            return
        time.sleep(.05)
    raise Refused("Windows could not confirm maximization.")


def guard_caption(screen, action):
    """A later pixel click must not reverse an already verified maximize step."""
    x, y = screen.point(action)
    left, top, right, _ = win32gui.GetWindowRect(screen.window)
    if right - 5 * win32api.GetSystemMetrics(win32con.SM_CXSIZE) <= x < right and (
            top <= y < top + 2 * win32api.GetSystemMetrics(win32con.SM_CYSIZE)):
        raise Refused("Window is already maximized. Skipped another window-control click.")


def chrome_address(handle):
    browser = Desktop(backend="uia").window(handle=handle).wrapper_object()
    for field in browser.descendants(class_name="OmniboxViewViews"):
        if field.is_visible() and native_parent(field, handle, "LocationBarView"):
            return field
    raise Refused("Could not identify Chrome's address bar.")


def native_parent(control, handle, parent):
    # Children of a web document can imitate a button's name and role.
    found = False
    for _ in range(14):
        control = control.parent()
        if control is None or control.element_info.control_type == "Document":
            return False
        if control.handle == handle:
            return found
        if control.element_info.class_name == parent:
            found = True
    return False


def native_click(screen, action, check, probe=False):
    """Aim before review. Only recognized native operations can execute here."""
    handle = screen.window
    point = screen.point(action)
    check()
    if foreground() != handle or root_at(point) != handle or input_held():
        raise Refused("The window, target or input state changed.")
    pyautogui.moveTo(*point, duration=.08, _pause=False)
    check()
    if tuple(pyautogui.position()) != point or foreground() != handle or root_at(point) != handle:
        raise Refused("The pointer or active window changed.")
    if not is_chrome(handle) or not simple_click(action):
        return False
    try:
        item = Desktop(backend="uia").from_point(*point)
        element = item.element_info
        if element.process_id != window_pid(handle) or not item.is_visible() or not item.is_enabled():
            return False
        kind = element.class_name
        if kind == "BrowserAppMenuButton" and native_parent(item, handle, "ToolbarView"):
            perform = item.expand
        elif kind == "OmniboxViewViews" and native_parent(item, handle, "LocationBarView"):
            perform = item.set_focus
        elif (kind == "TabStripControlButton" and element.name in ("New Tab", "New tab")
              and native_parent(item, handle, "HorizontalTabStripRegionViewOld")):
            perform = item.invoke
        else:
            return False
    except Exception:
        return False
    if probe:
        return True
    check()
    if foreground() != handle or root_at(point) != handle:
        raise Refused("Chrome lost focus before the action.")
    perform()
    if kind == "OmniboxViewViews":
        # Focusing a verified native edit is idempotent. Never replay a web click.
        time.sleep(.16)
        check()
        if foreground() == handle and not item.has_keyboard_focus():
            field = chrome_address(handle)
            check()
            if foreground() == handle and field == item and not input_held():
                field.set_focus()
            if not field.has_keyboard_focus():
                raise Changed("Chrome's address field did not receive focus.")
    return True


def browser_state(handle):
    """Read only the browser-owned Incognito badge and address field."""
    if not is_chrome(handle):
        return None
    browser = Desktop(backend="uia").window(handle=handle).wrapper_object()
    badges = browser.descendants(class_name="AvatarToolbarButton")
    private = any(b.element_info.name.startswith("Incognito") and b.is_visible()
                  and native_parent(b, handle, "ToolbarView") for b in badges)
    for field in browser.descendants(class_name="OmniboxViewViews"):
        if field.is_visible() and native_parent(field, handle, "LocationBarView"):
            return private, field.iface_value.CurrentValue
    return None


def focused_control(handle):
    # Include the focus child. Chromium may use a single HWND for multiple DOM controls.
    from ctypes import wintypes
    class ThreadInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD)] + [
            (field, wintypes.HWND) for field in
            ("active", "focus", "capture", "menu", "move", "caret")
        ] + [("rect", wintypes.RECT)]
    info = ThreadInfo()
    info.size = ctypes.sizeof(info)
    thread, pid = win32process.GetWindowThreadProcessId(handle)
    if not USER.GetGUIThreadInfo(thread, ctypes.byref(info)):
        raise Refused("Could not verify the focused control.")
    return pid, info.focus


def global_shortcut(action,ui_pid,check):
    """With no active target, only permit an OS chord while the bar still owns focus."""
    if not system_chord(action):
        raise Changed("Choose a target window first.")
    def guard():
        check()
        if (foreground() and not panel_active(ui_pid)) or input_held():
            raise Changed("An application gained focus. Use the fresh view.")
        pyautogui.failSafeCheck()
    key_gesture(action,guard,check)


def target_details(screen, action, ui_pid):
    name = action["action"]
    handle = screen.window
    if not handle or window_pid(handle) == ui_pid or foreground() != handle:
        raise Changed("The target lost focus. Choose the active application on the next view.")
    if restricted_surface(handle) and name not in POINT | {"shortcut","enter","type"}:
        raise Changed("Use a visible control or keyboard shortcut on this surface.")
    point = screen.point(action) if name in POINT else None
    if point and root_at(point) != handle:
        raise Changed("Target is covered or outside the active window.")
    title = {"type": "Type literal text", "enter": "Press Enter", "click": (action.get("value") or "left").title()+" click",
             "scroll": "Scroll " + action.get("value", ""), "move": "Move pointer",
             "drag":"Drag selection", "navigate": "Open in the current Chrome tab", "shortcut": "Keyboard shortcut"}[name]
    detail = screen.title
    if point:
        detail += f"\nScreen position  {point[0]}, {point[1]}"
        if name=="drag":
            end = screen.end_point(action)
            destination = root_at(end)
            if not destination or window_pid(destination)==ui_pid:
                raise Changed("Select a visible destination outside Airshift.")
            detail += f" to {end[0]}, {end[1]}"
        if action.get("modifiers") or action.get("value") or action.get("repeat",1)>1:
            detail += f"\n{action.get('modifiers','')} {action.get('value','')} x{action.get('repeat',1)}"
        preview = visible_area(screen.image, screen.location(point))
        ImageDraw.Draw(preview).ellipse((86, 37, 104, 55), outline="#ff477e", width=3)
        preview = preview.resize((380, 184))
    else:
        if name in ("type", "navigate","shortcut"):
            detail += "\n\n" + action["value"]
        preview = screen.image.copy()
        preview.thumbnail((440, 230))
    return {"title": title, "detail": detail, "handle": handle,
            "image": jpeg(preview, 93)}, focused_control(handle)


def verify_target(before, after, action, ui_pid, focus, stable_field=False, live_control=False):
    if before.window != after.window or before.size != after.size:
        raise Refused("Focus left the approved window. No input was sent.")
    if before.title != after.title and not stable_field:
        raise Changed("The title changed in the same window.")
    _, active = target_details(after, action, ui_pid)
    if active != focus:
        raise Changed("Keyboard focus changed.")
    # An ordinary wheel gesture targets the scroll region, not the pixels of
    # a button. target_details already rechecked visibility and window ownership.
    if action["action"]=="scroll" and not action.get("modifiers"):
        return
    if action["action"] in POINT:
        point = before.location(before.point(action))
        if action["action"]=="drag":
            end = before.location(before.end_point(action))
            if difference(visible_area(before.image,end),visible_area(after.image,end))>12:
                raise Changed("The drop destination changed.")
        if not live_control and difference(visible_area(before.image, point), visible_area(after.image, point)) > 12:
            raise Changed("The area under the pointer changed.")
    elif not stable_field and action["action"] not in ("navigate", "shortcut") and difference(before.image, after.image) > 1.2:
        raise Changed("The screen changed before input.")


def unicode_text(value, check):
    """Literal UTF-16 input with no macro or hotkey parser."""
    from ctypes import wintypes
    class Key(ctypes.Structure):
        _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("extra", ctypes.c_size_t)]
    class Data(ctypes.Union):
        _fields_ = [("key", Key), ("mouse", ctypes.c_byte * (32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24))]
    class Input(ctypes.Structure):
        _fields_ = [("kind", wintypes.DWORD), ("data", Data)]
    for offset in range(0, len(value), 24):
        units = value[offset:offset + 24].encode("utf-16-le")
        events = []
        for index in range(0, len(units), 2):
            unit = int.from_bytes(units[index:index + 2], "little")
            for flags in (4, 6):
                events.append(Input(1, Data(key=Key(0, unit, flags, 0, 0))))
        check()
        if USER.SendInput(len(events), (Input * len(events))(*events), ctypes.sizeof(Input)) != len(events):
            raise Refused("Input interrupted. Check the field before continuing.")


def wheel(down, detents=3):
    # PyAutoGUI's Windows backend passes the raw delta to mouse_event.
    pyautogui.scroll((-120 if down else 120) * detents)


def input_held():
    return any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18, 91, 92))


def undo_browser_back():
    """One guarded Back step for a user's 'leave it' or 'forget it' correction."""
    handle = foreground()
    if not is_chrome(handle) or input_held():
        raise Refused("No active Chrome page to return from.")
    pyautogui.hotkey("alt", "left")
    return "Went back to the previous page."


def undo_close_tab():
    """Close only a Chrome tab that this task opened and the user asked to drop."""
    handle = foreground()
    if not is_chrome(handle) or input_held():
        raise Refused("No active Chrome tab to close.")
    pyautogui.hotkey("ctrl", "w")
    return "Closed the tab opened for the cancelled request."


def keep_hover(handle, point):
    """Refresh only an agent-owned hover. Never chase the user or issue a click."""
    x, y = point
    other = (x + 1, y)
    if (foreground() != handle or tuple(pyautogui.position()) != point or input_held()
            or not pyautogui.onScreen(*other) or root_at(point) != handle or root_at(other) != handle):
        return False
    pyautogui.moveTo(*other, _pause=False)
    # Give the browser a render frame so Windows cannot merge the two moves.
    time.sleep(.032)
    if foreground() != handle or tuple(pyautogui.position()) != other or input_held():
        return False
    pyautogui.moveTo(*point, _pause=False)
    return True


def submit_address(field, requested, guard):
    """Dismiss Chrome's inline completion without authorizing a suggested URL."""
    def read():
        guard()
        if not field.has_keyboard_focus():
            raise Refused("The address bar lost focus before submission.")
        return field.iface_value.CurrentValue

    # Only a bare HTTPS origin and its root slash represent the same request.
    # Preserve every character of explicit paths, query strings and fragments.
    origin = "https://" + urlsplit(requested).netloc
    allowed = {origin, origin + "/"} if requested in (origin, origin + "/") else {requested}
    current = read()
    if current not in allowed:
        # Chrome normally highlights just the suggested suffix. Delete dismisses
        # it without accepting the suggestion or editing browser history.
        prefix = origin + "/" if requested == origin else requested
        if not current or not current.startswith(prefix) or read() != current:
            raise Refused("The address changed before submission.")
        pyautogui.press("delete", _pause=False)
        time.sleep(.06)
    if read() not in allowed:
        raise Refused("Chrome still shows a different address. Nothing was submitted.")
    pyautogui.press("enter")


def _release_key(key):
    try:
        pyautogui.keyUp(key,_pause=False)
    except pyautogui.FailSafeException:
        # The corner stop must never strand modifiers. Only release owned input.
        pyautogui.platformModule._keyUp(key)


def _release_mouse(button):
    try:
        pyautogui.mouseUp(button=button,_pause=False)
    except pyautogui.FailSafeException:
        pyautogui.platformModule._mouseUp(*pyautogui.position(),button)


def _hold_keys(stack,keys,check):
    for key in keys:
        check()
        pyautogui.keyDown(key,_pause=False)
        stack.callback(_release_key,key)


def _pause(seconds,check):
    until = time.monotonic()+seconds
    while (remaining:=until-time.monotonic())>0:
        check()
        pyautogui.failSafeCheck()
        time.sleep(min(.02,remaining))


def key_gesture(action,guard,check):
    keys = chord(action["value"])
    for i in range(action.get("repeat",1)):
        if i:
            _pause(.045,check)
        guard()
        with ExitStack() as stack:
            _hold_keys(stack,keys,check)
            _pause(action.get("duration_ms",0)/1000,check)


def _move(start,end,ms,check):
    steps = max(1,round(ms/16))
    current = start
    for n in range(1,steps+1):
        if ms:
            _pause(ms/1000/steps,check)
        check()
        if tuple(pyautogui.position())!=current:
            raise Refused("Pointer moved during the gesture.")
        current = tuple(round(a+(b-a)*n/steps) for a,b in zip(start,end))
        pyautogui.moveTo(*current,_pause=False)


def pointer_button(action,point,check):
    value = action.get("value","")
    count = {"double":2,"triple":3}.get(value,action.get("repeat",1))
    button = value if value in ("right","middle") else "left"
    owner = root_at(point)
    with ExitStack() as keys:
        if action.get("modifiers"):
            _hold_keys(keys,chord(action["modifiers"],modifiers=True),check)
        for n in range(count):
            if n:
                _pause(.075,check)
            check()
            if tuple(pyautogui.position())!=point or root_at(point)!=owner:
                raise Refused("The click target moved.")
            if action.get("duration_ms"):
                with ExitStack() as held:
                    pyautogui.mouseDown(button=button,_pause=False)
                    held.callback(_release_mouse,button)
                    _pause(action["duration_ms"]/1000,check)
            else:
                pyautogui.click(button=button,_pause=False)


def pointer_motion(action,screen,point,check):
    name = action["action"]
    with ExitStack() as stack:
        if action.get("modifiers"):
            _hold_keys(stack,chord(action["modifiers"],modifiers=True),check)
        check()
        if name=="move":
            _move(tuple(pyautogui.position()),point,action.get("duration_ms",0),check)
        elif name=="scroll":
            direction = action["value"]
            count = action.get("repeat",3)
            if direction in ("left","right"):
                # The bundled PyAutoGUI Windows hscroll forwards to vertical scroll.
                USER.mouse_event(0x01000,0,0,120*count*(1 if direction=="right" else -1),0)
            else:
                wheel(direction=="down",count)
        else:
            end = screen.end_point(action)
            button = action["value"]
            pyautogui.mouseDown(button=button,_pause=False)
            stack.callback(_release_mouse,button)
            try:
                _move(point,end,action.get("duration_ms") or 360,check)
                check()
                if tuple(pyautogui.position())!=end:
                    raise Refused("Drop target moved.")
            except Exception:
                if foreground()==screen.window:
                    pyautogui.press("esc",_pause=False)
                raise


def dispatch(action, screen, approved, check, confirm_live=None):
    """One prevalidated action. New actions cannot inherit a prior approval."""
    action = checked(action)
    if action.get("relative"):
        action = screen.absolute(action)
    name = action["action"]
    if name not in REVIEW | {"move", "chrome"}:
        raise Refused("This action has no Windows executor.")
    if name in REVIEW and not approved:
        raise Refused("This action requires a one-time approval.")

    def guard():
        check()
        if name != "chrome" and foreground() != screen.window:
            raise Refused("Focus left the approved window.")
        if input_held():
            raise Refused("Release mouse buttons and modifier keys, then try again.")
        if name in POINT and root_at(screen.point(action)) != screen.window:
            raise Refused("The target is no longer visible.")
        pyautogui.failSafeCheck()

    if name == "chrome":
        path = chrome_path()
        guard()
        subprocess.Popen([path, "about:blank"])
    elif name=="shortcut":
        key_gesture(action,guard,check)
    elif name=="navigate":
        guard()
        if not is_chrome(screen.window):
            raise Refused("This operation requires the active Chrome browser.")
        field = chrome_address(screen.window)
        guard()
        # Stay in the observed window and profile. Never launch another browser
        # process for a destination or turn model text into command-line flags.
        field.set_focus()
        guard()
        if not field.has_keyboard_focus():
            raise Changed("The address bar did not receive focus.")
        field.iface_value.SetValue(action["value"])
        time.sleep(.12)
        submit_address(field, action["value"], guard)
    elif name in ("type","enter"):
        if confirm_live and not confirm_live():
            raise Changed("Search field changed before input.")
        if name=="type":
            unicode_text(action["value"], guard)
            return
        guard()
        pyautogui.press("enter")
    else:
        point = screen.point(action)
        guard()
        def still_active():
            check()
            if foreground()!=screen.window:
                raise Refused("Focus moved during the gesture.")
        if name=="move":
            if tuple(pyautogui.position())==point:
                keep_hover(screen.window,point)
            else:
                pointer_motion(action,screen,point,still_active)
            return
        if tuple(pyautogui.position()) != point:
            pyautogui.moveTo(*point, duration=.08, _pause=False)
        guard()
        if tuple(pyautogui.position()) != point:
            raise Refused("The pointer was moved.")
        if name in ("click","drag"):
            if confirm_live is not None:
                if not confirm_live() or tuple(pyautogui.position()) != point:
                    raise Changed("The live control moved or disappeared.")
                guard()
                pointer_button(action,point,still_active)
                return
            # A hover can open a menu under the pointer after the user reviewed it.
            x, y = point
            region = (max(0, x-55), max(0, y-25), min(x+55, screen.size[0]), min(y+25, screen.size[1]))
            before = screen.image.crop((*screen.location(region[:2]), *screen.location(region[2:])))
            after = pyautogui.screenshot().convert("RGB")
            after.thumbnail(SCREEN_LIMIT)
            after = after.crop((*screen.location(region[:2]), *screen.location(region[2:])))
            if difference(before, after) > 24 or tuple(pyautogui.position()) != point:
                raise Changed("Hover changed the target before the click.")
            guard()
        if name=="click":
            pointer_button(action,point,still_active)
        else:
            pointer_motion(action,screen,point,still_active)
