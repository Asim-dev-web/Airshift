"""Plan one bounded Notepad task and validate it before execution."""

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEMO_COMMAND = "Write a three-item packing list and save it as packing.txt."


@dataclass(frozen=True)
class Plan:
    text: str
    filename: str


def validate_plan(data):
    if set(data) != {"text", "filename"}:
        raise ValueError("The plan must provide text and one filename.")
    text, filename = data["text"], data["filename"]
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("The plan needs between 1 and 4,000 characters of text.")
    if any(ord(char) < 32 and char not in "\r\n\t" for char in text):
        raise ValueError("The document contains unsupported control characters.")
    if not isinstance(filename, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}\.txt", filename, re.IGNORECASE
    ):
        raise ValueError("Use a simple .txt filename, without a folder path.")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", filename[:-4], re.I):
        raise ValueError("That filename is reserved by Windows.")
    return Plan(text.replace("\r\n", "\n").replace("\r", "\n"), filename)


def make_plan(command, key, model):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", model):
        raise ValueError("Enter a valid Gemini model ID.")
    schema = {
        "type": "object",
        "properties": {
            "supported": {"type": "boolean"},
            "text": {"type": "string"},
            "filename": {"type": "string"},
        },
        "required": ["supported", "text", "filename"],
    }
    payload = {
        "systemInstruction": {"parts": [{"text": (
            "You generate one short, plain-text document for a blank Notepad "
            "tab and choose its .txt filename. Return supported=false and "
            "empty strings if the request requires any other action, external "
            "information, or access to private data. Use the requested filename "
            "if valid, otherwise choose a short filename with letters, digits, "
            "spaces, underscores or hyphens. Never use folder paths. Return "
            "only the document body as text, without Markdown code fences."
        )}]},
        "contents": [{"parts": [{"text": command}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": schema,
            "maxOutputTokens": 4096,
        },
    }
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 429:
            raise RuntimeError("Gemini quota reached. Check your AI Studio limits.") from None
        raise RuntimeError(f"Gemini returned HTTP {error.code}. Check the key and model.") from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError("Gemini could not be reached. Check your connection.") from None
    try:
        candidate = result["candidates"][0]
        parts = candidate["content"]["parts"]
        plan = json.loads("".join(
            part.get("text", "") for part in parts if not part.get("thought")
        ))
        if plan.pop("supported") is not True:
            raise ValueError("Ask Airshift to write and save one short Notepad document.")
        return validate_plan(plan)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise RuntimeError("Gemini returned an incomplete plan.") from None
