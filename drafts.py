"""Create reviewed UTF-8 files, never overwrite, evaluate, or run their contents."""
import os
from pathlib import Path
import re
import subprocess
import time
import controls

from controls import Refused

FOLDER = Path.home() / "Documents" / "Airshift Drafts"
EDITORS = {"vscode": "Visual Studio Code", "notepad": "Notepad"}
FORMATS = frozenset("txt md py js ts json css html c cpp java go rs csv".split())


def is_notepad(handle):
    if not handle or not controls.win32gui.IsWindow(handle) or controls.win32gui.GetClassName(handle)!="Notepad":
        return False
    exe = controls.executable_path(handle)
    packages = Path(os.environ["ProgramFiles"]) / "WindowsApps"
    return bool(exe and (exe == editor_path("notepad") or (
        exe.is_relative_to(packages) and exe.name.lower()=="notepad.exe"
        and exe.relative_to(packages).parts[0].lower().startswith("microsoft.windowsnotepad_"))))


def note(value, check, stop, opened=None):
    """Write only to a fresh, verified blank Notepad editor. No shell or clipboard."""
    from desktop import Notepad, Desktop
    desktop = Desktop(backend="uia")
    check()
    def tabs(handle):
        return {tuple(element.element_info.element.GetRuntimeId())
                for element in desktop.window(handle=handle).descendants(control_type="TabItem")}
    existing = {}
    if not opened:
        for window in desktop.windows(class_name="Notepad",visible_only=True):
            if is_notepad(window.handle):
                existing[window.handle] = tabs(window.handle)
        check()
        subprocess.Popen([str(editor_path("notepad"))])
    deadline = time.monotonic()+5
    while time.monotonic()<deadline:
        check()
        handle = controls.foreground()
        if opened and handle != opened[0]:
            raise Refused("Focus moved away from the new Notepad tab.")
        if is_notepad(handle):
            try:
                pad = Notepad(handle,desktop,stop)
                if handle in existing and not tabs(handle)-existing[handle]:
                    time.sleep(.08)
                    continue
                contents = pad.inspect()
                editor = pad.editor
                identity = (handle,tuple(editor.element_info.element.GetRuntimeId()))
                if (identity[1] and editor.class_name() in ("RichEditD2DPT","Edit","RichEdit20W")
                        and editor.element_info.element.CurrentHasKeyboardFocus and contents==""
                        and (not opened or identity==opened)):
                    break
            except (RuntimeError, AttributeError):
                pass
        time.sleep(.1)
    else:
        raise Refused("Could not verify a blank Notepad editor. No text was entered.")
    if value:
        check()
        pad.check()
        if pad.read() or not editor.element_info.element.CurrentHasKeyboardFocus or not is_notepad(handle):
            raise Refused("The new Notepad tab changed before writing.")
        pad.write(value)
        pad.verify(value)
    return identity


def editor_path(editor):
    if editor == "notepad":
        choices = [Path(os.environ["SystemRoot"]) / "System32/notepad.exe"]
    elif editor == "vscode":
        choices = [Path(os.environ["LOCALAPPDATA"]) / "Programs/Microsoft VS Code/Code.exe",
                   Path(os.environ["ProgramFiles"]) / "Microsoft VS Code/Code.exe"]
    else:
        raise Refused("Choose a supported editor.")
    for path in choices:
        if path.is_file():
            return path
    raise Refused(f"{EDITORS[editor]} was not found.")


def destination(filename):
    if (not isinstance(filename, str)
            or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_ -]{0,72}\.[a-zA-Z0-9]{1,6}", filename)
            or filename.split(".")[-1].lower() not in FORMATS
            or (os.path.isreserved(filename) if hasattr(os.path, "isreserved") else Path(filename).is_reserved())
            or " ." in filename):
        raise Refused("Use a plain text or source filename with no folder or special characters.")
    return FOLDER / filename


def review(action):
    editor = action.get("editor", "")
    if editor:
        editor_path(editor)
    if action["action"] == "open_editor":
        return {"title": "Open editor", "detail": EDITORS[editor], "handle": 0}
    path = destination(action.get("filename"))
    if os.path.lexists(path):
        raise Refused("A file with that name already exists. Nothing was overwritten.")
    opening = f"\nOpen in {EDITORS[editor]}" if editor else ""
    return {"title": "Create a new file", "handle": 0,
            "detail": f"{path}{opening}\n\n{action.get('value', '')}"}


def execute(action, approved, check):
    if not approved:
        raise Refused("This action requires a one-time approval.")
    check()
    executable = editor_path(action["editor"]) if action.get("editor") else None
    path = None
    result = ""
    if action["action"] == "create_file":
        path = destination(action.get("filename"))
        content = action.get("value", "").encode("utf-8")
        check()
        try:
            FOLDER.mkdir(parents=True, exist_ok=True)
            if FOLDER.resolve() != FOLDER.absolute():
                raise Refused("The draft folder redirects to another location.")
            check()
            with path.open("xb") as f:
                f.write(content)
            if path.read_bytes() != content:
                raise Refused("The saved file could not be verified. Check the draft folder.")
        except FileExistsError:
            raise Refused("File already exists. Nothing was overwritten.") from None
        except OSError:
            raise Refused("Could not finish saving the file. Check the draft folder.") from None
        result = f"Created and verified {path.name} in Documents/Airshift Drafts. "
    if executable:
        check()
        args = [str(executable)]
        if action["editor"] == "vscode":
            args.append("--new-window")
        if path:
            args.append(str(path))
        try:
            subprocess.Popen(args)
        except OSError:
            raise Refused(result + "The editor failed to launch.") from None
        result += f"Requested {EDITORS[action['editor']]} to open. Verify on screen."
    return result.strip()
