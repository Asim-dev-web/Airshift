"""Read the active Chrome document with Windows accessibility APIs.

Keep live UIA elements on the Windows thread. Only compact observations and
opaque references cross into the model session.
"""
from dataclasses import dataclass
from collections import Counter
from itertools import count
import re
import time
from urllib.parse import urlsplit

from pywinauto import Desktop
from pywinauto.uia_defines import NoPatternInterfaceError
from _ctypes import COMError

import controls
from controls import Refused

_snapshots = count(1)


def address(handle):
    value = controls.chrome_address(handle).iface_value.CurrentValue
    return value if "://" in value else "https://" + value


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
    raise Refused("Chrome has no accessible page yet. Wait for it to load.")


def scroll(page, down, handle, check, point=None, detents=3):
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
    controls.pyautogui.moveTo(x, y, duration=.17)
    guard(handle, check)
    if controls.root_at((x, y)) != handle or tuple(controls.pyautogui.position()) != (x, y):
        raise Refused("The pointer moved before scrolling.")
    if controls.input_held():
        raise Refused("Release mouse buttons and modifier keys to scroll.")
    controls.wheel(down, detents)
    time.sleep(.43)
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

    def describe(self):
        return {reference: link.summary for reference, link in self.links.items()}


def inspect(handle, check, down=None, point=None):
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
            numbers = nearby_numbers(item, area)
            if numbers:
                summary["nearby"] = numbers
            links[f"L{snapshot}_{len(links) + 1}"] = Link(title, url, summary)
            seen.add(url)
            if len(links) == 65:
                break
        except (COMError, NoPatternInterfaceError, ValueError):
            continue
    guard(handle, check)
    if address(handle) != source:
        raise controls.Changed("The page changed during inspection.")
    return Inventory(handle, source, links, moved)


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
            rect, area = item.rectangle(), page.rectangle()
            bottom = min(area.bottom, controls.pyautogui.size()[1])
            if area.top + 82 <= rect.mid_point().y <= bottom - 50:
                break
            down = rect.mid_point().y > bottom - 50
            if last_direction is not None and down != last_direction:
                break
            last_direction = down
            if address(handle) != inventory.source:
                raise controls.Changed("The page changed while scrolling.")
            if scroll(page, down, handle, check, detents=3 if bottom - area.top > 560 else 1) is False:
                break
        for _ in range(2):
            guard(handle, check)
            rect = item.rectangle()
            point = tuple(rect.mid_point())
            if not area.top < point[1] < bottom or not controls.pyautogui.onScreen(*point):
                raise controls.Changed("The link is still outside the viewport.")
            if controls.root_at(point) != handle:
                raise Refused("The link is covered.")
            controls.pyautogui.moveTo(*point, duration=.2)
            time.sleep(.24)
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
                raise controls.Changed("The browser preview disagrees with the original destination.")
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
        if element.element_info.control_type == "Hyperlink":
            return (element.element_info.name.strip() == link.title
                    and element.iface_value.CurrentValue == link.url)
        element = element.parent()
    return False


def follow(inventory, link, check):
    previous_title = controls.win32gui.GetWindowText(inventory.handle)
    locate(inventory, link, check, click=True)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        check()
        handle = controls.foreground()
        if handle != inventory.handle or not controls.is_chrome(handle):
            return "Focus changed after the click. Check the new screen."
        current = address(handle)
        if current != inventory.source:
            # Navigation can commit before the old page has been painted over.
            settle = time.monotonic() + 1.8
            while (time.monotonic() < settle
                   and controls.win32gui.GetWindowText(handle) == previous_title):
                guard(handle, check)
                time.sleep(.15)
            time.sleep(.45)
            guard(handle, check)
            current = address(handle)
            return ("The selected destination opened." if current == link.url else
                    "Address changed. Check the resulting page before claiming success.")
        time.sleep(.22)
    return "No navigation detected. The click was issued once. Verify the screen or ask the user."
