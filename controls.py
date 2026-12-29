"""Screen observations and the only path from model requests to Windows input."""
import base64
import ctypes
import io
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pyautogui
import win32api
import win32con
import win32gui
import win32process
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat
from pywinauto import Desktop

# Never treat an arbitrary click, website or edit as harmless.
ACTIONS = {
    "maximize": "Maximize the active window once. No coordinates.",
    "search": "Search in the active Chrome tab. Put the exact user-supplied query in value.",
    "chrome": "Open Chrome with a blank tab.",
    "incognito": "Open a new Chrome Incognito window. Optional value is a complete HTTPS URL to open directly in that window.",
    "navigate": "Open a complete https:// URL in a new Chrome tab. Put URL in value.",
    "move": "Move pointer to normalized x,y in the visible primary screen.",
    "click": "Single left click at normalized x,y.",
    "scroll": "Scroll at x,y. Set value to down or up.",
    "inspect": "Read ordered links and nearby numbers from the active browser page.",
    "reveal": "Scroll to a link. Put its exact reference from the latest inventory in value.",
    "follow": "Move to and click a link. Put its exact reference from the latest inventory in value.",
    "type": "Insert literal single-line value in the focused control. No shortcuts.",
    "enter": "Press Enter in the focused window.",
    "wait": "Wait for loading or an animation to settle.",
    "done": "Finish with a concise answer or verified result in reason.",
    "ask": "Pause for missing information or when stuck. Put question in reason.",
}
OPEN = frozenset(("chrome", "navigate", "incognito"))
# The only pre-authorized endpoints. Page interaction never depends on this list.
HOME_SITES = {"youtube": "youtube.com", "google": "google.com",
              "github": "github.com", "wikipedia": "wikipedia.org"}
SEARCH_PROVIDERS = {"google": ("/search", "q"), "youtube": ("/results", "search_query")}
REVIEW = frozenset(("navigate", "incognito", "click", "type", "enter", "scroll"))
POINT = frozenset(("click", "move", "scroll"))
APPROVED_KEYS = frozenset(("action", "reason", "value", "x", "y", "frame"))
USER = ctypes.windll.user32
USER.GetForegroundWindow.restype = ctypes.c_void_p
FONT = ImageFont.truetype("segoeuib.ttf", 16)


class Refused(Exception):
    """The request cannot safely be dispatched."""


class Changed(Refused):
    """Discard the current grant and look again before retrying."""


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
    if not isinstance(value, str) or len(value) > 1500:
        raise Refused("Invalid value.")
    if any(not ch.isprintable() for ch in value):
        raise Refused("Hidden characters and multiline input are blocked.")
    if name == "scroll" and "x" not in action and "y" not in action:
        action = dict(action, x=630, y=620)
    if name in POINT:
        for axis in ("x", "y"):
            if type(action.get(axis)) is not int or not 0 <= action[axis] <= 1000:
                raise Refused("Invalid screen location.")
    if name == "scroll" and value not in ("down", "up"):
        raise Refused("Unknown scroll direction.")
    if name == "type" and not value.strip():
        raise Refused("Missing text.")
    if name == "navigate" or (name == "incognito" and value):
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
    return win32gui.GetAncestor(win32gui.WindowFromPoint(point), win32con.GA_ROOT)


def foreground():
    return USER.GetForegroundWindow() or 0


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

    def point(self, action):
        return tuple(round((length - 1) * action[k] / 1000)
                     for k, length in zip(("x", "y"), self.size))

    def encoded(self):
        image = self.image.copy()
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 105, 23), fill="#191430")
        draw.text((5, 0), f"VIEW {self.number}", font=FONT, fill="#ffffff")
        return jpeg(image)

    def location(self, point):
        return tuple(round(p * extent / screen)
                     for p, extent, screen in zip(point, self.image.size, self.size))


def capture(number, ui_pid):
    handle = foreground()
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
    image.thumbnail((1440, 1000))
    title = win32gui.GetWindowText(handle)[:180] if handle else ""
    return Screen(number, handle, title, image, size, time.monotonic())


def chrome_path():
    for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.getenv(base):
            path = Path(os.environ[base]) / "Google/Chrome/Application/chrome.exe"
            if path.is_file():
                return str(path)
    raise Refused("Google Chrome was not found in a standard installation folder.")


def is_chrome(handle):
    """Check executable identity before trusting browser UI Automation properties."""
    if not handle or win32gui.GetClassName(handle) != "Chrome_WidgetWin_1":
        return False
    try:
        process = win32api.OpenProcess(0x1000, False, window_pid(handle))
        size = ctypes.c_ulong(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(process)), 0, path, ctypes.byref(size)):
            return False
        return Path(path.value) == Path(chrome_path())
    except (OSError, Refused, win32api.error):
        return False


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


def search_tab(screen, query, provider, check):
    """Only fixed search endpoints can bypass review. Keep the selected tab and profile."""
    handle = screen.window

    def guard():
        check()
        if foreground() != handle or not is_chrome(handle):
            raise Refused("Focus the Chrome window to search.")
        if any(win32api.GetAsyncKeyState(key) & 0x8000 for key in (16, 17, 18, 91, 92)):
            raise Refused("Release modifier keys and retry.")

    guard()
    field = chrome_address(handle)
    before = field.iface_value.CurrentValue
    if not provider:
        provider = next((name for name in SEARCH_PROVIDERS
                         if same_site("https://" + HOME_SITES[name], before)), None)
        if not provider:
            if before and not before.startswith(("about:blank", "chrome://newtab")):
                return None
            provider = "google"
    path, param = SEARCH_PROVIDERS[provider]
    root = "https://www." + HOME_SITES[provider] + path
    url = root + "?" + urlencode({param: query})
    guard()
    field.set_focus()
    guard()
    if not field.has_keyboard_focus():
        raise Refused("Chrome's address field did not receive focus.")
    field.iface_value.SetValue(url)
    time.sleep(.12)
    guard()
    if not field.has_keyboard_focus() or field.iface_value.CurrentValue != url:
        raise Refused("The search address changed before submission.")
    pyautogui.press("enter")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        check()
        if foreground() != handle:
            raise Refused("Focus changed while checking the search.")
        current = field.iface_value.CurrentValue
        parts = urlsplit(current if "://" in current else "https://" + current)
        if (not field.has_keyboard_focus() and same_site(root, current)
                and parts.path == urlsplit(root).path and parse_qs(parts.query).get(param) == [query]):
            return HOME_SITES[provider]
        time.sleep(.2)
    raise Refused("Could not confirm the search address. Check the active tab.")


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


def native_click(screen, action, check):
    """Aim before review. Only recognized native operations can execute here."""
    handle = screen.window
    point = screen.point(action)
    check()
    if foreground() != handle or root_at(point) != handle or input_held():
        raise Refused("The window, target or input state changed.")
    pyautogui.moveTo(*point, duration=.18)
    check()
    if tuple(pyautogui.position()) != point or foreground() != handle or root_at(point) != handle:
        raise Refused("The pointer or active window changed.")
    if not is_chrome(handle):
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


def same_site(requested, observed):
    actual = urlsplit(observed if "://" in observed else "https://" + observed)
    expected = urlsplit(requested)
    return (actual.scheme == "https" and actual.hostname is not None
            and actual.hostname.removeprefix("www.") == expected.hostname.removeprefix("www."))


def requested_home(action, request):
    """Only exact homepages named by the user qualify. Never trust the model's reason."""
    url = action.get("value", "")
    if action["action"] == "incognito" and not url:
        return True
    if action["action"] not in ("navigate", "incognito"):
        return False
    match = re.fullmatch(r"https://(?:www\.)?([a-z.]+)/?", url)
    return bool(match and any(match[1] == host and re.search(r"\b" + site + r"\b", request, re.I)
                              for site, host in HOME_SITES.items()))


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


def target_details(screen, action, ui_pid):
    name = action["action"]
    if name in ("navigate", "incognito"):
        title = "Open in Chrome Incognito" if name == "incognito" else "Open a new Chrome tab"
        return {"title": title, "detail": action.get("value", "Blank tab"), "handle": 0}, None
    handle = screen.window
    if not handle or window_pid(handle) == ui_pid or foreground() != handle:
        raise Refused("Focus the target application and try again.")
    if win32gui.GetClassName(handle) in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW",
                                        "Progman", "WorkerW", "Shell_TrayWnd"):
        raise Refused("Terminal, desktop and taskbar input are blocked.")
    point = screen.point(action) if name in POINT else None
    if point and root_at(point) != handle:
        raise Refused("Target is covered or outside the active window.")
    title = {"type": "Type literal text", "enter": "Press Enter", "click": "Left click",
             "scroll": "Scroll " + action.get("value", ""), "move": "Move pointer"}[name]
    detail = screen.title
    if point:
        detail += f"\nScreen position  {point[0]}, {point[1]}"
        preview = visible_area(screen.image, screen.location(point))
        ImageDraw.Draw(preview).ellipse((86, 37, 104, 55), outline="#ff477e", width=3)
        preview = preview.resize((380, 184))
    else:
        if name == "type":
            detail += "\n\n" + action["value"]
        preview = screen.image.copy()
        preview.thumbnail((440, 230))
    return {"title": title, "detail": detail, "handle": handle,
            "image": jpeg(preview, 93)}, focused_control(handle)


def verify_target(before, after, action, ui_pid, focus):
    if before.window != after.window or before.title != after.title or before.size != after.size:
        raise Refused("Window changed. Request a fresh action.")
    _, active = target_details(after, action, ui_pid)
    if active != focus:
        raise Refused("Keyboard focus changed.")
    if action["action"] in POINT:
        point = before.location(before.point(action))
        if difference(visible_area(before.image, point), visible_area(after.image, point)) > 2:
            raise Changed("The area under the pointer changed.")
    elif difference(before.image, after.image) > 1.2:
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


def dispatch(action, screen, approved, check, request=""):
    """One prevalidated action. New actions cannot inherit a prior approval."""
    name = checked(action)["action"]
    if name not in REVIEW | {"move", "chrome"}:
        raise Refused("This action has no Windows executor.")
    if name in REVIEW and not approved and not requested_home(action, request):
        raise Refused("This action requires a one-time approval.")

    def guard():
        check()
        if name not in OPEN and foreground() != screen.window:
            raise Refused("Focus left the approved window.")
        if input_held():
            raise Refused("Release mouse buttons and modifier keys, then try again.")
        if name in POINT and root_at(screen.point(action)) != screen.window:
            raise Refused("The target is no longer visible.")
        pyautogui.failSafeCheck()

    if name in OPEN:
        path = chrome_path()
        guard()
        flags = ["--incognito", "--new-window"] if name == "incognito" else []
        url = action.get("value") if name != "chrome" else None
        subprocess.Popen([path, *flags, url or "about:blank"])
    elif name == "type":
        unicode_text(action["value"], guard)
    elif name == "enter":
        guard()
        pyautogui.press("enter")
    else:
        point = screen.point(action)
        guard()
        pyautogui.moveTo(*point, duration=.18)
        guard()
        if tuple(pyautogui.position()) != point:
            raise Refused("The pointer was moved.")
        if name == "click":
            # A hover can open a menu under the pointer after the user reviewed it.
            x, y = point
            region = (max(0, x-55), max(0, y-25), min(x+55, screen.size[0]), min(y+25, screen.size[1]))
            before = screen.image.crop((*screen.location(region[:2]), *screen.location(region[2:])))
            after = pyautogui.screenshot().convert("RGB")
            after.thumbnail((1440, 1000))
            after = after.crop((*screen.location(region[:2]), *screen.location(region[2:])))
            if difference(before, after) > 10 or tuple(pyautogui.position()) != point:
                raise Changed("Hover changed the target before the click.")
            guard()
            pyautogui.click()
        elif name == "scroll":
            wheel(action["value"] == "down")
