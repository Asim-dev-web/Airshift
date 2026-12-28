"""Airshift worker. The WPF panel owns input and receives JSON events."""
import base64
import io
import json
from pathlib import Path
import sys
import threading
import time

from engine import Plan, make_plan

OUTPUT = Path(__file__).resolve().parent / "demo"


def emit(kind, message):
    print(json.dumps({"kind": kind, "message": message}), flush=True)


def run(request, stop):
    from desktop import Desktop, Notepad, Stopped, export_text
    from pyautogui import FailSafeException

    started = time.perf_counter()
    try:
        target = Notepad(request["handle"], Desktop(backend="uia"), stop)
        target.check()
        if request["preview"]:
            image = target.capture()
            image.thumbnail((1100, 780))
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            emit("image", base64.b64encode(buffer.getvalue()).decode("ascii"))
            emit("done", "Captured a local preview.")
            return

        if target.inspect() not in ("", "\n"):
            raise RuntimeError("Open a blank Notepad tab before running a task.")
        if request["demo"]:
            filename = "packing.txt"
            counter = 2
            while (OUTPUT / filename).exists():
                filename = f"packing-{counter}.txt"
                counter += 1
            plan = Plan("Packing list\n- Water bottle\n- Phone charger\n- Rain jacket", filename)
        else:
            emit("log", f"Requesting a plan from {request['model']}.")
            plan = make_plan(request["command"], request["key"], request["model"])
        emit("log", f"Plan ready in {time.perf_counter() - started:.2f}s.")
        target.check()
        path = OUTPUT / plan.filename
        if path.exists():
            raise FileExistsError(f"{plan.filename} already exists. Choose a new filename.")
        if target.inspect() not in ("", "\n"):
            raise RuntimeError("The Notepad tab changed during planning.")
        emit("log", f"Writing in Notepad, then saving {plan.filename}.")
        target.write(plan.text)
        export_text(path, plan.text, target.check)
        emit("log", f"Verified {path}")
        emit("done", f"Saved {plan.filename} in {time.perf_counter() - started:.2f}s.")
    except (Stopped, FailSafeException):
        emit("done", "Stopped. Check Notepad for any text already entered.")
    except Exception as error:
        emit("error", str(error) or type(error).__name__)


def main():
    pipe = open(0, "rb", buffering=0, closefd=False)
    request = json.loads(pipe.readline())
    stop = threading.Event()

    def wait_for_stop():
        # An unbuffered read lets Python exit while stdin remains open.
        pipe.read(1)
        stop.set()

    threading.Thread(target=wait_for_stop, daemon=True).start()
    run(request, stop)


if __name__ == "__main__":
    main()
