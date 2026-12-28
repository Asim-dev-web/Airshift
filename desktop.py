"""Local Windows input, observation and verified export."""

import ctypes
import os
import tempfile
import time

import pyautogui
from pywinauto import Desktop, keyboard
from pywinauto.uia_defines import NoPatternInterfaceError
from _ctypes import COMError

USER32 = ctypes.windll.user32


class Stopped(Exception):
    pass


def notepad_windows(desktop):
    return [
        window for window in desktop.windows(class_name="Notepad", visible_only=True)
        if window.window_text()
    ]


class Notepad:
    def __init__(self, handle, desktop, stop):
        self.window = desktop.window(handle=handle).wrapper_object()
        if self.window.class_name() != "Notepad":
            raise RuntimeError("Select a Notepad window.")
        self.stop = stop
        self.editor = None

    def check(self, foreground=True):
        if self.stop.is_set():
            raise Stopped()
        if foreground and USER32.GetForegroundWindow() != self.window.handle:
            raise RuntimeError("Focus left the selected Notepad window. Run again to continue.")

    def focus(self):
        self.check(foreground=False)
        self.window.set_focus()
        self.check()

    def inspect(self):
        for control_type in ("Document", "Edit"):
            for control in self.window.descendants(control_type=control_type):
                if control.is_visible() and control.is_enabled():
                    self.editor = control
                    return self.read()
        raise RuntimeError("Airshift could not identify the Notepad editor.")

    def read(self):
        try:
            value = self.editor.iface_value.CurrentValue
        except (NoPatternInterfaceError, COMError):
            value = self.editor.iface_text.DocumentRange.GetText(-1)
        return value.replace("\r\n", "\n").replace("\r", "\n")

    def write(self, text):
        self.check()
        try:
            value = self.editor.iface_value
            if not value.CurrentIsReadOnly:
                value.SetValue(text)
                self.verify(text)
                return
        except NoPatternInterfaceError:
            pass
        except COMError:
            if self.read() not in ("", "\n"):
                raise
        self.type_text(text)
        self.verify(text)

    def type_text(self, text):
        self.check()
        self.editor.set_focus()
        self.check()
        pyautogui.hotkey("ctrl", "end")
        special = set("+^%~(){}[]")
        for start in range(0, len(text), 48):
            self.check()
            chunk = "".join(
                "{" + char + "}" if char in special else char
                for char in text[start:start + 48]
            )
            units = chunk.encode("utf-16-le")
            chunk = "".join(chr(units[index] | units[index + 1] << 8)
                            for index in range(0, len(units), 2))
            keyboard.send_keys(chunk, pause=0, with_spaces=True,
                               with_tabs=True, with_newlines=True)

    def verify(self, text):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            self.check()
            if self.read() in (text, text + "\n"):
                return
            self.stop.wait(0.05)
        raise RuntimeError("Airshift could not verify the text in Notepad.")

    def capture(self):
        self.check()
        rect = self.window.rectangle()
        width, height = pyautogui.size()
        if not (0 <= rect.left < rect.right <= width and
                0 <= rect.top < rect.bottom <= height):
            raise RuntimeError("Move the entire Notepad window onto the primary monitor.")
        return pyautogui.screenshot(
            region=(rect.left, rect.top, rect.width(), rect.height())
        )


def export_text(path, text, check):
    """Publish the verified text atomically without replacing an existing file."""
    path.parent.mkdir(exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", delete=False, dir=path.parent
        ) as stream:
            temporary = stream.name
            stream.write(text)
        check()
        os.rename(temporary, path)
        temporary = None
        if path.read_text(encoding="utf-8") != text:
            raise RuntimeError("The saved file did not pass verification.")
    finally:
        if temporary is not None:
            os.unlink(temporary)
