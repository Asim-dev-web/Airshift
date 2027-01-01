"""Read the active Chrome document with Windows accessibility APIs.

Keep live UIA elements on the Windows thread. Only compact observations and
opaque references cross into the model session.
"""
from dataclasses import dataclass
from collections import Counter
from itertools import count
import re
import time
from urllib.parse import urlsplit, unquote

from pywinauto import Desktop
from pywinauto.uia_defines import IUIA, NoPatternInterfaceError
from pywinauto.uia_element_info import UIAElementInfo
from pywinauto.controls.uiawrapper import UIAWrapper
from _ctypes import COMError

import controls
import playback
from permissions import Target, origin, CAPTION, PICKER, PROFILE, PROFILE_CHOICE, BROWSE, RISK, PROFILE_ACTION, DELETION
from controls import Refused

_snapshots = count(1)


def raw_address(handle):
    """Read the toolbar address, or the active document URL in fullscreen or app mode."""
    try:
        return controls.chrome_address(handle).iface_value.CurrentValue
    except (Refused, COMError, NoPatternInterfaceError, AttributeError, TypeError):
        pass
    try:
        browser = Desktop(backend="uia").window(handle=handle).wrapper_object()
        for page in browser.descendants(control_type="Document"):
            if (page.element_info.automation_id == "RootWebArea" and page.is_visible()):
                url = page.iface_value.CurrentValue
                if url and origin(url):
                    return url
    except (COMError, NoPatternInterfaceError, AttributeError, TypeError):
        pass
    raise Refused("Could not identify Chrome's address bar or page URL.")


def address(handle):
    value = raw_address(handle)
    return value if "://" in value else "https://" + value


def control_page(handle, item, *, root=False):
    """Never infer HTTPS from a shortened address for automatic grants."""
    raw = raw_address(handle)
    unknown = "unverified:" + raw
    for _ in range(40):
        if not root:
            item = item.parent()
        root = False
        if item is None:
            return unknown
        if item.element_info.control_type != "Document":
            continue
        if item.element_info.automation_id != "RootWebArea":
            return unknown
        if item.element_info.element.GetRuntimeId() != document(handle, lambda: None).element_info.element.GetRuntimeId():
            return unknown
        try:
            url = item.iface_value.CurrentValue
        except (COMError, NoPatternInterfaceError):
            url = raw
        if not url or not origin(url):
            return unknown
        short = url.removeprefix("https://").rstrip("/")
        if raw.removeprefix("https://").rstrip("/") in (short, short.removeprefix("www.")):
            return url
        # A search-as-you-type update can land between the two reads.
        try:
            fresh = raw_address(handle)
        except Refused:
            return unknown
        if (fresh != raw and fresh.removeprefix("https://").rstrip("/") in (short,short.removeprefix("www."))
                and item.iface_value.CurrentValue == url):
            return url
        return unknown
    return unknown


def shareable_link(url):
    """Exclude credentials, authentication callbacks and signed links from automatic reuse."""
    if (not isinstance(url,str) or not url.startswith("https://") or len(url)>1400
            or re.search(r'[\s\\<>"\x00-\x1f\x7f]',url)):
        return False
    try:
        parts = urlsplit(url)
        if not origin(url) or parts.username is not None or parts.password is not None:
            return False
        decoded = unquote(parts.path+"?"+parts.query+"#"+parts.fragment)
        return not re.search(
            r"(?i)[\x00-\x1f\x7f]|(?:^|[/?#;&.])(?:access[_-]?token|id[_-]?token|token|auth|"
            r"authorization|session(?:id)?|password|secret|api[_-]?key|key|code|sig(?:nature)?|"
            r"x-amz-[^=&#]+|x-goog-signature|oauth2?|reset-password)(?:[=/;&?#]|$)",decoded)
    except (ValueError,UnicodeError):
        return False


def current_link(view,check):
    """Read the top-level document, never clipboard text or a pending address-bar edit."""
    handle = view.window
    def verify():
        check()
        if (not controls.is_chrome(handle) or controls.foreground()!=handle
                or controls.win32gui.GetWindowText(handle)[:180]!=view.title):
            raise controls.Changed("The source page changed. Check the current tab before saving its link.")
    try:
        verify()
        page = document(handle,check)
        url = page.iface_value.CurrentValue
        if not shareable_link(url):
            raise controls.Changed("Cannot reuse this address. Look for a public share link on the page.")
        verified = control_page(handle,page,root=True)
        verify()
        if verified!=url or page.iface_value.CurrentValue!=url:
            raise controls.Changed("The tab and address do not agree. Wait for navigation to finish.")
        return url
    except (COMError,NoPatternInterfaceError,AttributeError,TypeError,OSError,controls.win32gui.error):
        raise controls.Changed("Chrome did not expose a stable page address. Inspect the source tab.") from None


def media_label(item, name):
    """A bare Off could control anything. Require a named caption group."""
    if name.strip().lower() not in ("off", "on"):
        return name
    parent = item.parent()
    for _ in range(5):
        if not parent or parent.element_info.control_type == "Document":
            break
        label = parent.element_info.name.strip()
        if CAPTION.fullmatch(label):
            return "Captions " + name
        parent = parent.parent()
    return name


def avatar_caption(item):
    """Read one adjacent caption for an otherwise unlabeled avatar."""
    card = item if item.element_info.control_type == "Button" else item.parent()
    if not card or card.element_info.control_type not in ("Group", "ListItem", "Custom", "Button"):
        return ""
    children = card.children()
    if len(children) != 2 or not any(c.element_info.control_type == "Image" for c in children):
        return ""
    names = [child.element_info.name.strip() for child in children
             if child.element_info.control_type == "Text" and child.is_visible()]
    return names[0] if len(names) == 1 else ""


def profile_context(item, name):
    """Find a nearby viewer picker, never trusting the model's description of a click."""
    if (not re.fullmatch(r"[\w .’'\-]{1,48}", name) or PROFILE.fullmatch(name)
            or PROFILE_CHOICE.fullmatch(name) or BROWSE.fullmatch(name) or CAPTION.fullmatch(name)
            or name.casefold() in ("search", "search button", "send", "send message", "send prompt")):
        return ""
    node = item
    for _ in range(5):
        node = node.parent()
        if not node or node.element_info.control_type in ("Hyperlink", "Button", "Window"):
            break
        if node.element_info.control_type == "Document":
            # Some browsers flatten the entire picker into the root document.
            if item.element_info.control_type in ("Image", "Button", "ListItem", "RadioButton"):
                for child in node.children()[:6]:
                    if child.element_info.control_type in ("Text", "Header"):
                        title = child.element_info.name.strip()
                        if PICKER.fullmatch(title) and child.is_visible():
                            return title
            break
        label = node.element_info.name.strip()
        if RISK.search(label) or PROFILE_ACTION.search(label):
            break
        if PICKER.fullmatch(label):
            return label
        # A picker is often an unnamed group with a separate visible heading.
        if node.element_info.control_type in ("Group", "Pane", "List", "Custom"):
            for child in node.children()[:8]:
                if child.element_info.control_type in ("Text", "Group", "Header"):
                    title = child.element_info.name.strip()
                    if PICKER.fullmatch(title) and child.is_visible():
                        return title
    return ""


def picker_visible(handle, check):
    """Check short visible headings before accepting a completion report."""
    return any(PICKER.fullmatch(line.strip()) for line in visible_text(handle, check).splitlines())


def click_target(handle, point):
    """Capture the actual control at the pointer, including its document and identity."""
    for attempt in range(3):
        if attempt:
            time.sleep(.07)
        target = _hit_control(handle, point)
        if target is not None and (target.role!="Document" or attempt==2):
            return target
    return None


def centered_control(page, point):
    """Some composited players hit-test to Document even over a visible button.
    Accept only a unique accessible control at its precise visible center.
    Ambiguous surfaces cannot inherit the page's automatic click grant.
    """
    matches = []
    for node in page.descendants()[:500]:
        info = node.element_info
        if info.control_type not in ("Button","MenuItem","RadioButton","CheckBox","ListItem","Text","Edit","Hyperlink"):
            continue
        box = node.rectangle()
        if (box.left<=point[0]<box.right and box.top<=point[1]<box.bottom
                and node.is_visible() and node.is_enabled()):
            if info.element.CurrentIsPassword:
                raise Refused("Password fields require manual input.")
            if info.name.strip():
                matches.append(node)
    if not matches:
        return None
    actionable = [item for item in matches if item.element_info.control_type!="Text"]
    choices = actionable or matches
    if len(choices)>1:
        centers = [node for node in choices if all(abs(a-b)<=4 for a,b in zip(node.rectangle().mid_point(),point))]
        if len(centers)==1:
            ancestor_ids = set()
            parent = centers[0].parent()
            while parent and parent.element_info.control_type!="Document":
                ancestor_ids.add(tuple(parent.element_info.element.GetRuntimeId()))
                parent = parent.parent()
            if all(node is centers[0] or tuple(node.element_info.element.GetRuntimeId()) in ancestor_ids for node in choices):
                choices = centers
    if len(choices)!=1 or any(abs(a-b)>4 for a,b in zip(choices[0].rectangle().mid_point(),point)):
        raise controls.Changed("Several controls or an edge cover this point. Use a visible control's center.")
    return choices[0]


def _hit_control(handle, point):
    if not controls.is_chrome(handle) or controls.foreground() != handle:
        return None
    try:
        item = Desktop(backend="uia").from_point(*point)
        fallback = None
        background = True
        for _ in range(8):
            if not item or item.element_info.control_type == "Document":
                break
            info = item.element_info
            role = info.control_type
            if role not in ("Group","Custom","Pane"):
                background = False
            if info.element.CurrentIsPassword:
                raise Refused("Password fields require manual input.")
            if role in ("Edit", "ComboBox", "Hyperlink", "Button", "MenuItem", "Image", "CheckBox", "RadioButton", "TabItem", "ListItem", "Text", "Group", "Custom"):
                if role in ("Group","Custom") and (fallback or not info.name.strip()):
                    item = item.parent()
                    continue
                if not item.is_visible() or not item.is_enabled():
                    return None
                rid = tuple(info.element.GetRuntimeId())
                if not rid:
                    return None
                url = item.iface_value.CurrentValue if role == "Hyperlink" else ""
                name = info.name.strip() or info.element.CurrentHelpText or ""
                if role in ("Text", "ListItem") and not name:
                    item = item.parent()
                    continue
                inferred = False
                if role == "Image" and not name:
                    name = avatar_caption(item)
                    inferred = True
                if role == "Button" and not name:
                    parent = item.parent()
                    # An icon-only button can acquire its tab's accessible
                    # label only after the navigation strip expands.
                    if parent and parent.element_info.control_type == "TabItem":
                        name = parent.element_info.name.strip()
                    if not name:
                        name = avatar_caption(item) or (fallback.label if fallback and fallback.role == "Image" else "")
                        inferred = True
                if role in ("Button", "MenuItem", "CheckBox", "RadioButton"):
                    name = media_label(item, name)
                picker = ""
                if role in ("Button", "MenuItem", "RadioButton", "TabItem", "Image", "ListItem", "Text"):
                    picker = profile_context(item, name)
                if inferred and not picker:
                    name = ""
                if name.casefold() in ("yes","ok","continue","confirm","proceed","apply","done") or not name:
                    parent = item.parent()
                    for _ in range(4):
                        if not parent or parent.element_info.control_type == "Document":
                            break
                        context = parent.element_info.name.strip()
                        if DELETION.search(context):
                            name = "Possible deletion " + name
                            break
                        parent = parent.parent()
                try:
                    page = control_page(handle, item)
                except Refused:
                    page = ""
                target = Target(role, name, rid, page, url, picker)
                if role not in ("Image", "Text", "ListItem", "Group", "Custom"):
                    return target
                if not fallback or (picker and not fallback.picker):
                    fallback = target
            item = item.parent()
        # A video surface can be exposed only as its top-level Document.
        # Never grant this to browser chrome, a nested frame, or an unknown widget.
        if (not fallback and background and item and item.element_info.control_type == "Document"
                and item.element_info.automation_id == "RootWebArea"
                and item.is_visible() and item.is_enabled()):
            rect = item.rectangle()
            if not (rect.left<=point[0]<rect.right and rect.top<=point[1]<rect.bottom):
                return None
            rid = tuple(item.element_info.element.GetRuntimeId())
            page = control_page(handle, item, root=True)
            if rid and origin(page):
                try:
                    candidate = centered_control(item,point)
                except controls.Changed:
                    return None
                if candidate:
                    info = candidate.element_info
                    try:
                        if control_page(handle,candidate)!=page:
                            return None
                    except Refused:
                        return None
                    url = candidate.iface_value.CurrentValue if info.control_type=="Hyperlink" else ""
                    return Target(info.control_type,media_label(candidate,info.name.strip()),
                                  tuple(info.element.GetRuntimeId()),page,url)
                return Target("Document", "", rid, page)
        return fallback
    except (COMError, NoPatternInterfaceError, AttributeError, TypeError, RuntimeError, Refused):
        return None


def edit_value(item):
    """Read the same canonical field contents for observation and pre-input checks."""
    try:
        value = item.iface_value.CurrentValue
    except NoPatternInterfaceError:
        value = item.iface_text.DocumentRange.GetText(1600)
    if not isinstance(value, str):
        return None
    # Chromium exposes a rich editor's final paragraph delimiter as text.
    # Quill also exposes its empty placeholder as if the user had typed it.
    classes = set((item.element_info.class_name or "").split())
    if {"ql-editor", "ql-blank"} <= classes:
        return ""
    if value.endswith(("\n","\r")) and "multiline=true" in (item.element_info.element.CurrentAriaProperties or ""):
        return value.removesuffix("\n").removesuffix("\r")
    return value


def keyboard_target(handle):
    """Keep the local element identity and contents out of the model context."""
    if not controls.is_chrome(handle) or controls.foreground() != handle:
        return None
    try:
        field = IUIA().iuia.GetFocusedElement()
        if field.CurrentIsPassword:
            raise Refused("Password fields require manual input.")
        item = UIAWrapper(UIAElementInfo(field))
        if item.element_info.control_type not in ("ComboBox", "Edit"):
            return None
        title = ("Browser address bar" if item.element_info.class_name == "OmniboxViewViews"
                 else item.element_info.name.strip()[:90] or "Unlabeled input")
        page = (address(handle) if title == "Browser address bar" else control_page(handle, item))
        if title != "Browser address bar":
            if field.CurrentAriaRole == "searchbox" or "search" in (field.CurrentHelpText or "").casefold():
                title = "Search " + title
            elif ("ProseMirror" in (item.element_info.class_name or "").split()
                  and "multiline=true" in (field.CurrentAriaProperties or "")):
                title = "Message " + title
        value = edit_value(item)
        if not isinstance(value, str):
            return None
        return (title, tuple(field.GetRuntimeId()), page, value)
    except (COMError, NoPatternInterfaceError, AttributeError, TypeError):
        return None


def selection_state(item, role):
    """Expose active choices without inferring selection from keyboard focus."""
    try:
        aria = item.element_info.element.CurrentAriaProperties or ""
        for key in ("selected", "checked", "pressed"):
            match = re.search(r"(?:^|;)" + key + r"=(true|false)(?:;|$)", aria, re.I)
            if match:
                return {key:match.group(1).lower()=="true"}
        if role in ("RadioButton","TabItem","ListItem"):
            return {"selected":bool(item.iface_selection_item.CurrentIsSelected)}
        if role in ("Button","CheckBox","MenuItem") and item.element_info.element.GetCurrentPropertyValue(30041):
            state = item.iface_toggle.CurrentToggleState
            if state in (0,1):
                return {"pressed" if role == "Button" else "checked":bool(state)}
    except (AttributeError, TypeError, COMError, NoPatternInterfaceError):
        pass
    return {}


def setting_group(item, inspect_heading=False):
    """Distinguish the same label in separate audio and subtitle menus."""
    for _ in range(4):
        item = item.parent()
        if not item or item.element_info.control_type == "Document":
            break
        name = item.element_info.name.strip()
        if not name and inspect_heading and item.element_info.control_type in ("Group","List","Pane"):
            headings = [child.element_info.name.strip() for child in item.children()[:3]
                        if child.element_info.control_type in ("Text","Header") and child.is_visible()]
            if len(headings)==1:
                name = headings[0]
        if re.fullmatch(r"(?:closed )?(?:captions?|subtitles?|cc)(?: language)?",name,re.I):
            return "captions"
        if re.fullmatch(r"(?:audio|spoken)(?: tracks?| languages?)?|languages?",name,re.I):
            return "audio"
    return ""


def visible_controls(handle, check, deadline=None, *, matches=None):
    """Provide screen-relative centers, roles and labels, including icon-only controls."""
    if not controls.is_chrome(handle) or controls.foreground() != handle:
        return []
    page = document(handle, check)
    area = page.rectangle()
    w, h = controls.pyautogui.size()
    results = []
    headings = []
    nodes = page.descendants()
    # Portals and onboarding dialogs often mount at the end of a large document.
    tail = min(80, len(nodes))
    for item in nodes[-tail:] + nodes[:min(620-tail, len(nodes)-tail)]:
        check()
        if deadline and time.monotonic() >= deadline:
            break
        try:
            role = item.element_info.control_type
            if role in ("Text","Header"):
                label = item.element_info.name.strip()
                if matches and label and matches(label[:500]) and item.is_visible():
                    rect = item.rectangle()
                    left,right = max(0,area.left,rect.left),min(w,area.right,rect.right)
                    top,bottom = max(0,area.top,rect.top),min(h,area.bottom,rect.bottom)
                    if bottom>top and right>left:
                        results.append(dict(role="Text",label=label[:120],topic_match=True,
                            x=round(500*(left+right)/(w-1)),y=round(500*(top+bottom)/(h-1)),
                            clipped=rect.bottom>bottom or rect.top<top))
                if (playback.CAP.fullmatch(label) or re.fullmatch(r"audio(?: language)?",label,re.I)) and item.is_visible():
                    x,y=item.rectangle().mid_point()
                    if area.left<=x<area.right and area.top<=y<area.bottom:
                        headings.append((round(1000*x/(w-1)),round(1000*y/(h-1)),
                                         "captions" if playback.CAP.fullmatch(label) else "audio"))
                continue
            if role not in ("Edit", "ComboBox", "Button", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton", "Image", "ListItem", "Group"):
                continue
            rect = item.rectangle()
            left, right = max(0, area.left, rect.left), min(w, area.right, rect.right)
            top, bottom = max(0, area.top, rect.top), min(h, area.bottom, rect.bottom)
            if right-left < 8 or bottom-top < 8 or not item.is_visible():
                continue
            x, y = (left+right)//2, (top+bottom)//2
            if role in ("Edit","ComboBox") and item.element_info.element.CurrentIsPassword:
                continue
            full_label = item.element_info.name.strip()
            label = full_label[:85]
            if role == "Group" and not re.search(r"\b(menu|profile|account|avatar)\b",label,re.I):
                continue
            if role == "Image" and (rect.width() > 100 or rect.height() > 100):
                continue
            if not label and role == "Hyperlink":
                continue
            row = dict(role=role, label=label, x=round(1000*x/(w-1)), y=round(1000*y/(h-1)))
            if matches and matches(full_label[:500]):
                row["topic_match"] = True
            if role=="Hyperlink" and (rect.bottom>bottom or rect.top<top):
                row["clipped"] = True
            if role in ("Button","MenuItem","TabItem","CheckBox","RadioButton","ListItem"):
                row.update(selection_state(item, role))
                option = playback.option_label(label)
                track = bool(option.casefold() in ("off","none") or playback.language(label))
                if (track or any(key in row for key in ("pressed","selected","checked"))) and role!="TabItem":
                    group = setting_group(item,track)
                    if group:
                        row["setting"] = group
                    if track and option!=label and not any(k in row for k in ("pressed","selected","checked")):
                        row["checked"] = True
                if role=="ListItem" and (not label or "selected" not in row):
                    continue
            if not item.is_enabled():
                row["disabled"] = True
            if item.element_info.element.CurrentHasKeyboardFocus:
                row["focused"] = True
                if role in ("Edit", "ComboBox") and not item.element_info.element.CurrentIsPassword:
                    try:
                        row["empty"] = edit_value(item) == ""
                    except (COMError, NoPatternInterfaceError):
                        pass
            if role in ("Button","MenuItem","Hyperlink"):
                if re.fullmatch(
                        r"skip(?: for now| tour| intro| setup)?|not now|maybe later|dismiss|"
                        r"skip\s+(?:ad|ads|advertisement|video ad|this ad)(?:\s+in\s+\d+)?|"
                        r"skip\s+in\s+\d+|close\s+(?:ad|advertisement)|no thanks",label,re.I):
                    row["dismiss"] = True
                if re.fullmatch(r"skip(?:\s+(?:ad|ads|advertisement|video ad|this ad))?(?:\s+in\s+\d+)?|"
                                r"close\s+(?:ad|advertisement)",label,re.I):
                    row["ad_skip"] = True
            results.append(row)
        except (COMError, NoPatternInterfaceError):
            continue
    guard(handle, check)
    playback.associate_options(results,headings)
    # Prioritize direct evidence before the size cap. Reserve room for the
    # lower viewport even when toolbar actions fill the first 38 positions.
    results.sort(key=lambda r: (not r.get("topic_match"), not r.get("dismiss"), not r.get("focused"), not r.get("setting"), r["role"] not in ("Edit", "ComboBox", "MenuItem"),
                                r["y"], r["x"]))
    if matches and len(results)>48:
        lower = sorted((r for r in results if r["role"]=="Hyperlink" and r["y"]>=650),
                       key=lambda r:-r["y"])[:6]
        for row in lower:
            if row not in results[:48]:
                results.remove(row)
                results.insert(42,row)
    return results[:48]


def visible_text(handle, check):
    """Read short visible lines for a follow-up. Skip offscreen and covered text."""
    page = document(handle, check)
    area = page.rectangle()
    w, h = controls.pyautogui.size()
    rows = []
    for item in page.descendants(control_type="Text")[:500]:
        check()
        try:
            rect = item.rectangle()
            x, y = rect.mid_point()
            if (not 0 < x < w or not max(0, area.top) < y < min(area.bottom, h)
                    or not item.is_visible() or controls.root_at((x, y)) != handle):
                continue
            label = " ".join(item.element_info.name.split())[:320]
            if label and label not in rows:
                rows.append(label)
        except COMError:
            continue
    guard(handle, check)
    return "\n".join(rows[-35:])[-3400:]


def guard(handle, check):
    check()
    if controls.foreground() != handle or not controls.is_chrome(handle):
        raise Refused("Chrome lost focus. Stopped before interacting with another page.")


def document(handle, check):
    guard(handle, check)
    browser = Desktop(backend="uia").window(handle=handle).wrapper_object()
    for _ in range(8):
        guard(handle, check)
        for page in browser.descendants(control_type="Document"):
            if page.element_info.automation_id == "RootWebArea" and page.is_visible():
                return page
        time.sleep(.15)
    raise controls.Changed("Chrome has no accessible page yet. Check the visible screen.")


def scroll(page, down, handle, check, point=None, detents=5):
    """Use the wheel over the document and check for actual movement."""
    guard(handle, check)
    rect = page.rectangle()
    width, height = controls.pyautogui.size()
    x = min(width - 5, rect.left + int(rect.width() * .69))
    y = min(height - 5, rect.top + int(rect.height() * .63))
    if point and rect.left < point[0] < rect.right and rect.top < point[1] < rect.bottom:
        x, y = point
    if x < 0 or y < 0 or controls.root_at((x, y)) != handle:
        raise Refused("The page is covered. Bring Chrome into view.")
    try:
        bar = page.iface_scroll
        before = bar.CurrentVerticalScrollPercent
    except (COMError, NoPatternInterfaceError):
        bar = None
    if tuple(controls.pyautogui.position()) != (x, y):
        controls.pyautogui.moveTo(x, y, duration=.07, _pause=False)
    guard(handle, check)
    if controls.root_at((x, y)) != handle or tuple(controls.pyautogui.position()) != (x, y):
        raise Refused("The pointer moved before scrolling.")
    if controls.input_held():
        raise Refused("Release mouse buttons and modifier keys to scroll.")
    controls.wheel(down, detents)
    time.sleep(.21)
    guard(handle, check)
    if bar is None or before < 0:
        return None
    return abs(bar.CurrentVerticalScrollPercent - before) > .001


def nearby_numbers(link, page):
    """Only read small, local containers. Avoid pulling in an entire document."""
    result = []
    parent = link
    for _ in range(3):
        parent = parent.parent()
        if parent is None or parent.element_info.control_type == "Document":
            break
        if parent.rectangle().height() > page.height() * .7:
            break
        for item in parent.descendants(control_type="Text")[:8]:
            label = item.window_text().strip()
            if (len(label) <= 50 and re.search(r"\d", label)
                    and label != link.element_info.name and label not in result):
                result.append(label)
        if result:
            break
    return result[:3]


@dataclass(frozen=True)
class Link:
    title: str
    url: str
    summary: dict


@dataclass
class Inventory:
    handle: int
    source: str
    links: dict
    moved: bool | None = None
    matches: tuple = ()

    def describe(self):
        return {reference: link.summary for reference, link in self.links.items()}


def heading_hints(handle, check, request):
    page = document(handle, check)
    source = address(handle)
    matches = related_labels(page, page.rectangle(), check, request)
    guard(handle, check)
    if matches and address(handle) == source:
        return Inventory(handle, source, {}, matches=matches)


def related_labels(page, area, check, request):
    """Surface short offscreen headings that overlap the user's own words."""
    terms = label_terms(request)
    if not terms:
        return ()
    candidates = []
    for item in page.descendants(control_type="Text")[:1500]:
        check()
        try:
            label = " ".join(item.element_info.name.split())
            if not label or len(label)>70:
                continue
            overlap = label_terms(label) & terms
            if not overlap:
                continue
            bounds = item.rectangle()
            if bounds.height()<=0 or bounds.width()<=0 or area.top < bounds.mid_point().y < area.bottom:
                continue
            candidates.append((-len(overlap),len(label),label))
        except COMError:
            continue
    return tuple(dict.fromkeys(text for _,_,text in sorted(candidates)))[:5]


def inspect(handle, check, down=None, point=None, request=""):
    page = document(handle, check)
    source = address(handle)
    moved = scroll(page, down, handle, check, point) if down is not None else None
    area = page.rectangle()
    groups = {}
    positions = Counter()
    snapshot = next(_snapshots)
    links = {}
    seen = set()
    for index, item in enumerate(page.descendants(control_type="Hyperlink")[:180]):
        check()
        if index % 10 == 0:
            guard(handle, check)
        try:
            title = item.element_info.name.strip()
            if not title:
                continue
            url = item.iface_value.CurrentValue
            if not url or url in seen or not url.startswith("https://"):
                continue
            parts = urlsplit(url)
            if not parts.hostname or parts.username or parts.password:
                continue
            rect = item.rectangle()
            if rect.height() <= 0 or rect.width() <= 0:
                continue
            # Repeated links with the same role, style and URL shape form a list.
            route = parts.path.strip("/").split("/")[0]
            key = (parts.hostname, item.element_info.class_name, route if parts.query else "")
            group = groups.setdefault(key, len(groups) + 1)
            positions[group] += 1
            summary = {"title": title[:145], "group": group, "position": positions[group],
                       "visible": area.top + 60 <= rect.top and rect.bottom <= area.bottom}
            # Do not walk hundreds of offscreen parent trees on every wheel event.
            numbers = nearby_numbers(item, area) if summary["visible"] or (down is None and index < 10) else []
            if numbers:
                summary["nearby"] = numbers
            links[f"L{snapshot}_{len(links) + 1}"] = Link(title, url, summary)
            seen.add(url)
            if len(links) == 65:
                break
        except (COMError, NoPatternInterfaceError, ValueError):
            continue
    matches = related_labels(page,area,check,request) if request else ()
    guard(handle, check)
    if address(handle) != source:
        raise controls.Changed("The page changed during inspection.")
    return Inventory(handle, source, links, moved, matches)


def scroll_lane(page, item):
    """Prefer the nearest scrollable parent. Fall back to the target's column."""
    outer = page.rectangle()
    lane = outer
    parent = item.parent()
    for _ in range(12):
        if parent is None or parent.element_info.control_type == "Document":
            break
        try:
            if parent.iface_scroll.CurrentVerticallyScrollable:
                rect = parent.rectangle()
                if rect.height() > 60 and rect.width() > 10:
                    lane = rect
                    break
        except (COMError, NoPatternInterfaceError, AttributeError):
            pass
        parent = parent.parent()
    width, height = controls.pyautogui.size()
    top = max(0, outer.top, lane.top)
    bottom = min(height, outer.bottom, lane.bottom)
    left = max(0, outer.left, lane.left)
    right = min(width, outer.right, lane.right)
    if bottom - top < 50 or right - left < 10:
        raise controls.Changed("The scrollable panel is offscreen.")
    x = max(left + 4, min(item.rectangle().mid_point().x, right - 5))
    return (x, (top + bottom) // 2), top, bottom


def label_terms(label):
    """Loose matches help reveal a candidate only. Never use them for clicks."""
    return {word.removesuffix("s") for word in re.findall(r"\w+",label.casefold()) if len(word)>=4}


def label_rank(query, terms, label):
    if query == label:
        return 0
    if query in label:
        return 1
    if not terms or len(label)>90:
        return None
    overlap = terms & label_terms(label)
    if not overlap:
        return None
    return 2 + len(terms-overlap)


def find_text(handle, check, phrase):
    """Reveal a model-selected accessible label without a click, key or clipboard."""
    page = document(handle, check)
    source = address(handle)
    query = " ".join(phrase.casefold().split())
    terms = label_terms(query)
    options = []
    for item in page.descendants(control_type="Text")[:1500]:
        check()
        try:
            label = " ".join(item.element_info.name.casefold().split())
            if not query or not label or len(label) > 320:
                continue
            rank = label_rank(query,terms,label)
            if rank is None:
                continue
            rect = item.rectangle()
            if rect.width() > 0 and rect.height() > 0:
                options.append((rank, len(label), item))
        except COMError:
            continue
    if not options:
        return "No accessible match. Use another short label or scan a panel if more content can load."
    rank, _, item = min(options, key=lambda row: row[:2])
    for turn in range(9):
        guard(handle, check)
        if address(handle) != source:
            raise controls.Changed("Page changed while finding text.")
        try:
            lane, top, bottom = scroll_lane(page, item)
            rect = item.rectangle()
            cx, cy = rect.mid_point()
            if top + 35 < cy < bottom - 12 and item.is_visible() and controls.root_at((cx, cy)) == handle:
                kind = "Possible partial match" if rank>1 else "Matching text"
                return (f"{kind} in view ({len(options)} possible matches). Read the nearby value "
                        "on the fresh screen and verify the correct section. No click was issued.")
            if turn == 0:
                try:
                    item.iface_scroll_item.ScrollIntoView()
                    time.sleep(.18)
                    continue
                except (COMError, NoPatternInterfaceError, AttributeError):
                    pass
            distance = cy - (top + bottom)//2
            scroll(page, distance > 0, handle, check, lane, max(1, min(16, round(abs(distance)/115))))
            if abs(item.rectangle().top - rect.top) < 2:
                break
        except COMError:
            raise controls.Changed("The page replaced the matching text.") from None
    return "Match found but visibility is uncertain. Verify the latest view or try another route."


def locate(inventory, link, check, click=False):
    """Use the current bounding box and hit-test it after hover, before any click."""
    handle = inventory.handle
    page = document(handle, check)
    if address(handle) != inventory.source:
        raise controls.Changed("The page changed. Discarded the old link.")
    for item in page.descendants(control_type="Hyperlink")[:180]:
        check()
        if item.element_info.name.strip() != link.title or item.iface_value.CurrentValue != link.url:
            continue
        last_direction = None
        for _ in range(12):
            guard(handle, check)
            rect = item.rectangle()
            lane, top, bottom = scroll_lane(page, item)
            margin = min(65, (bottom - top) // 6)
            if top + margin <= rect.mid_point().y <= bottom - margin:
                break
            down = rect.mid_point().y > bottom - margin
            if last_direction is not None and down != last_direction:
                break
            last_direction = down
            if address(handle) != inventory.source:
                raise controls.Changed("The page changed while scrolling.")
            distance = abs(rect.mid_point().y - (top + bottom)//2)
            scroll(page, down, handle, check, point=lane, detents=max(1, min(12, round(distance / 125))))
            if abs(item.rectangle().top - rect.top) < 2:
                break
        # A card's center may contain a separate action. Probe other parts of
        # the same card, re-checking the exact link and URL at each position.
        for fx,fy in ((.5,.5),(.2,.5),(.75,.32),(.26,.74)):
            guard(handle, check)
            rect = item.rectangle()
            point = (rect.left+int(rect.width()*fx),rect.top+int(rect.height()*fy))
            if not top < point[1] < bottom or not controls.pyautogui.onScreen(*point):
                raise controls.Changed("The link is still outside the viewport.")
            if controls.root_at(point) != handle:
                raise controls.Changed("The link is covered. Inspect the visible controls.")
            if tuple(controls.pyautogui.position()) != point:
                controls.pyautogui.moveTo(*point, duration=.09, _pause=False)
                time.sleep(.12)
            guard(handle, check)
            if tuple(controls.pyautogui.position()) != point:
                raise Refused("Pointer moved. Stopped.")
            if address(handle) != inventory.source:
                raise controls.Changed("The page changed while targeting the link.")
            if not hit_link(point, link):
                # Chrome may report the document for the first accessibility hit.
                time.sleep(.12)
                if not hit_link(point, link):
                    continue
            preview = hover_destination(handle)
            if preview and preview != link.url:
                # Status bubbles can lag the hover or show a nested card action.
                time.sleep(.12)
                guard(handle,check)
                if hover_destination(handle)!=link.url or address(handle)!=inventory.source:
                    continue
            if hit_link(point, link):
                if click:
                    guard(handle, check)
                    if controls.input_held():
                        raise Refused("Release mouse buttons and modifier keys before clicking.")
                    if controls.root_at(point) != handle or tuple(controls.pyautogui.position()) != point:
                        raise Refused("The pointer or target moved.")
                    controls.pyautogui.click()
                return
        raise controls.Changed("The requested link did not stay under the pointer.")
    raise controls.Changed("The link moved or disappeared before input.")


def player_control(handle, name, check, expected_page, expected_id=None):
    page = document(handle,check)
    if address(handle)!=expected_page:
        raise controls.Changed("The player page changed.")
    matches = [node for node in page.descendants(control_type="Button")
               if node.element_info.name.strip().casefold()==name and node.is_visible() and node.is_enabled()]
    if len(matches)!=1:
        raise controls.Changed("Reveal the playback controls with move, then use the named button on the new view.")
    button = matches[0]
    point = tuple(button.rectangle().mid_point())
    guard(handle,check)
    if controls.root_at(point)!=handle or not origin(control_page(handle,button)):
        raise controls.Changed("The playback button is covered or its page is unverified.")
    hit = Desktop(backend="uia").from_point(*point)
    rid = tuple(button.element_info.element.GetRuntimeId())
    for _ in range(6):
        if not hit or hit.element_info.control_type=="Document":
            break
        if tuple(hit.element_info.element.GetRuntimeId())==rid:
            break
        if hit.element_info.control_type in ("Button","Edit","Hyperlink"):
            raise controls.Changed("A different control covers the playback button.")
        hit = hit.parent()
    else:
        raise controls.Changed("The player control is covered.")
    if not hit:
        raise controls.Changed("The player control is unavailable.")
    if hit.element_info.control_type=="Document":
        candidate = centered_control(hit,point)
        if not candidate or tuple(candidate.element_info.element.GetRuntimeId())!=rid:
            raise controls.Changed("Reveal the player controls again.")
    guard(handle,check)
    if expected_id is not None:
        if rid!=expected_id:
            raise controls.Changed("The playback button was replaced before input.")
        if address(handle)!=expected_page or button.element_info.name.strip().casefold()!=name:
            raise controls.Changed("The playback button changed.")
        try:
            button.iface_invoke.Invoke()
        except NoPatternInterfaceError:
            controls.pyautogui.moveTo(*point,duration=.08,_pause=False)
            time.sleep(.08)
            if (player_control(handle,name,check,expected_page)!=rid or controls.input_held()
                    or tuple(controls.pyautogui.position())!=point or controls.root_at(point)!=handle):
                raise controls.Changed("The playback control changed on hover.")
            guard(handle,check)
            controls.pyautogui.click()
    return rid


def seconds(timestamp):
    total = 0
    for field in timestamp.split(":"):
        total = 60*total+int(field)
    return total


def seek_player(view, action, check, expected_page):
    """Calibrate from two real timestamp previews on the same timeline."""
    handle = view.window
    goal = seconds(action["value"])
    x,y = view.point(action)
    page = document(handle,check)
    verified_page = control_page(handle,page,root=True)
    if not origin(verified_page):
        raise controls.Changed("The player page could not be verified.")
    rect = page.rectangle()
    left,right = max(0,rect.left),min(view.size[0],rect.right)-1
    # Native range values may be percentages. Require matching time readouts
    # for both current position and duration before interpreting them as seconds.
    for slider in page.descendants(control_type="Slider"):
        bounds = slider.rectangle()
        if not (bounds.left<=x<bounds.right and bounds.top<=y<bounds.bottom and slider.is_visible()
                and slider.is_enabled() and controls.root_at((x,y))==handle):
            continue
        label = slider.element_info.name or ""
        props = slider.element_info.element.CurrentAriaProperties or ""
        times = re.findall(r"(?<![\d:])(?:\d{1,2}:)?\d{1,3}:[0-5]\d(?![\d:])",props)
        if len(times)!=2 or not re.search(r"seek|playback|progress|timeline",label,re.I):
            continue
        try:
            span = slider.iface_range_value
            if (span.CurrentIsReadOnly or span.CurrentMinimum!=0 or abs(span.CurrentValue-seconds(times[0]))>2
                    or abs(span.CurrentMaximum-seconds(times[1]))>1 or goal>span.CurrentMaximum):
                continue
        except (NoPatternInterfaceError,COMError):
            continue
        guard(handle,check)
        if (control_page(handle,slider)!=verified_page or address(handle)!=expected_page
                or controls.input_held() or controls.root_at((x,y))!=handle):
            raise controls.Changed("The playback slider changed.")
        check()
        span.SetValue(float(goal))
        return f"Set the verified playback slider to {goal} seconds. Check the elapsed time on the new view."
    preview_name = re.compile(r"(?:current position thumbnail|seek(?: to)?|preview(?: at)?)\s*[:·-]?\s*(\d{1,3}:[0-5]\d(?::[0-5]\d)?)$",re.I)
    def timestamp(item):
        match = preview_name.fullmatch(item.element_info.name.strip())
        if match and item.is_visible() and item.is_enabled() and control_page(handle,item)==verified_page:
            return seconds(match[1])
        return None
    def sample(px):
        guard(handle,check)
        pt = (px,y)
        if (not left<=px<=right or not rect.top<=y<rect.bottom or controls.root_at(pt)!=handle
                or controls.input_held() or address(handle)!=expected_page):
            raise controls.Changed("The seek point is outside the active player.")
        controls.pyautogui.moveTo(*pt,duration=.07,_pause=False)
        for _ in range(5):
            time.sleep(.06)
            guard(handle,check)
            if tuple(controls.pyautogui.position())!=pt:
                raise controls.Changed("The pointer moved during timeline inspection.")
            item = Desktop(backend="uia").from_point(*pt)
            for _ in range(5):
                if not item:
                    break
                if item.element_info.control_type=="Document":
                    if item.element_info.automation_id=="RootWebArea":
                        node = centered_control(item,pt)
                        value = timestamp(node) if node else None
                        if value is not None:
                            return value
                    break
                value = timestamp(item)
                if value is not None:
                    return value
                if item.element_info.control_type in ("Button","Edit","Hyperlink"):
                    break
                item = item.parent()
        raise controls.Changed("No timestamp preview at that point. Reveal the seek bar and aim at the timeline.")
    position = sample(x)
    step = max(12, round((right-left)*.045))
    other = x+step if x+step<=right else x-step
    other_time = sample(other)
    slope = (other_time-position)/(other-x)
    if slope<=0:
        raise controls.Changed("The timestamp did not track the pointer. Inspect the timeline again.")
    if abs(sample(x)-position)>2:
        raise controls.Changed("The preview moved independently of the pointer. Inspect the timeline again.")
    px = round(x+(goal-position)/slope)
    for _ in range(3):
        actual = sample(px)
        if abs(actual-goal)<=max(2,min(6,round(slope/2))):
            guard(handle,check)
            if (address(handle)!=expected_page or tuple(controls.pyautogui.position())!=(px,y)
                    or controls.input_held() or controls.root_at((px,y))!=handle):
                raise controls.Changed("The timeline changed before seeking.")
            controls.pyautogui.click()
            return f"Clicked verified preview at {actual} seconds for target {goal}. Check the elapsed time on the next view."
        px += round((goal-actual)/slope)
    raise controls.Changed("The preview did not match the requested time. No seek click was sent.")


def hover_destination(handle):
    """Chrome may keep stale link properties after a page changes href on hover."""
    window = Desktop(backend="uia").window(handle=handle).wrapper_object()
    for bar in window.descendants(class_name="StatusView"):
        for label in bar.descendants(control_type="Text"):
            if label.is_visible() and controls.native_parent(label, handle, "StatusView"):
                destination = label.window_text().strip()
                if destination.startswith(("https://", "http://")):
                    return destination
    return None


def hit_link(point, link):
    element = Desktop(backend="uia").from_point(*point)
    for _ in range(5):
        if not element or element.element_info.control_type == "Document":
            return False
        if element.element_info.control_type in ("Button","Edit","ComboBox","CheckBox","RadioButton","MenuItem"):
            return False
        if element.element_info.control_type == "Hyperlink":
            return (element.element_info.name.strip() == link.title
                    and element.iface_value.CurrentValue == link.url)
        element = element.parent()
    return False


def follow(inventory, link, check):
    previous_title = controls.win32gui.GetWindowText(inventory.handle)
    locate(inventory, link, check, click=True)
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        check()
        handle = controls.foreground()
        if handle != inventory.handle or not controls.is_chrome(handle):
            return "Focus changed after the click. Check the new screen."
        current = address(handle)
        if current != inventory.source:
            # Navigation can commit before the old page has been painted over.
            settle = time.monotonic() + .9
            while (time.monotonic() < settle
                   and controls.win32gui.GetWindowText(handle) == previous_title):
                guard(handle, check)
                time.sleep(.15)
            time.sleep(.25)
            guard(handle, check)
            current = address(handle)
            return ("The selected destination opened." if current == link.url else
                    "Address changed. Check the resulting page before claiming success.")
        time.sleep(.22)
    return "No navigation detected. The click was issued once. Verify the screen or ask the user."
