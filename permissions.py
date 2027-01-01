"""Session-only action policy. Decisions depend on local observations, never model labels."""
from dataclasses import dataclass
import re
from urllib.parse import urlsplit, unquote, parse_qsl

from controls import Refused

LABELS = {
    "clicks": "Page clicks",
    "windows": "Windows and tabs", "navigate": "Open websites", "focus": "Focus text fields",
    "profile": "Profiles", "browse": "Browsing controls", "search": "Search", "compose": "Type chat messages",
    "captions": "Caption controls",
    "notepad": "Blank Notepad tabs", "media": "Downloads media",
    "send": "Send chat messages", "files": "Files and editors", "other": "Sensitive or unknown",
}
MANUAL = {"files", "other"}
DELETION = re.compile(r"delet|remov|eras|destroy|trash|purge|discard|deactivat|uninstall|"
                      r"wipe|empty.bin|clear (?:all|data|history|storage)|🗑", re.I)
DEFAULTS = {key: "allow" if key == "windows" else "ask" for key in LABELS}
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.ASCII)
# Exclusions are an additional check. A lack of warning words never grants access.
RISK = re.compile(
    r"delete|remove|erase|destroy|trash|deactivate|unsubscribe|uninstall|revoke|disconnect|"
    r"sign[ _-]?(?:in|out|up)|log[ _-]?(?:in|out)|logout|auth|password|passcode|passkey|"
    r"checkout|purchase|payment|billing|transfer|bank|credit|wallet|security|permission|"
    r"send money|donate|permanent|clear data|terminate|withdraw|cancel|remove access|"
    r"upload|download|publish|invite|confirm|subscribe|approve|authorize|accept|overwrite|"
    r"reset|execute|install|token|secret|api[ _-]?key|verification|recovery|two.factor|"
    r"\b(?:pay|buy|order|pin|otp|cvv|card|share|save|edit|change|admin|post|report|block|close)\b", re.I)
PRIVATE = re.compile(r"(?:\d[ -]?){8,}|[A-Za-z0-9_-]{28,}|[^\s]+@[^\s]+|https?://|www\.|[\\/]", re.I)
SENSITIVE_TEXT = re.compile(
    r"password|passcode|passkey|private key|api[ _-]?key|secret|token|verification code|"
    r"\b(?:otp|pin|cvv|card|bank|payment|pay|purchase|transfer|withdraw|authorize|approve)\b",re.I)
CHAT = re.compile(r"\b(?:chat|message|prompt|ask|conversation|compose)\b", re.I)
SEARCH = re.compile(r"\b(?:search|find|filter|query)\b", re.I)
SEND = re.compile(r"send(?: (?:message|prompt|chat|reply))?(?:\s*\(?enter\)?)?", re.I)
SEARCH_OPEN = re.compile(r"(?:(?:open|show|toggle) )?search(?: (?:button|tab|icon|menu|panel))?", re.I)
CAPTION = re.compile(
    r"(?:(?:toggle|enable|disable|show|hide|turn (?:on|off)) )?"
    r"(?:subtitles?(?: (?:and|&) audio)?|audio (?:and|&) subtitles|(?:closed )?captions?|cc)"
    r"(?:\s*(?:\(c\)|\(cc\)|[:·-]?\s*(?:on|off|menu|settings)))?", re.I)
PROFILE = re.compile(
    r"(?:(?:open|show|toggle|view|your|my|user|google)\s+){0,3}"
    r"(?:profile and account|profile|avatar|account|user|personal|profile picture)(?: (?:menu|icon|picture|options|dropdown))?"
    r"(?:\s*[:(].{1,100})?", re.I)


PICKER = re.compile(
    r"(?:who(?:['’]s| is) (?:watching|listening|playing)|(?:choose|select|switch|pick) "
    r"(?:(?:a|your|another) )?profiles?|profile (?:selection|picker|switcher))\s*[?？]?", re.I)
PROFILE_CHOICE = re.compile(
    r"(?:select|choose|switch to|use) (?:the )?profile(?:[ :\-]+[\w .’'\-]{1,48})?"
    r"|(?:select|choose|switch to|use) [\w .’'\-]{1,48} profile", re.I)
PROFILE_ACTION = re.compile(
    r"\b(?:add|manage|new|create|modify|rename|lock|unlock|update|set|settings|preferences|"
    r"continue|send|submit|next|start|join|switch account|exit|proceed|purchase|upgrade|trial|"
    r"ok|done|yes|agree|allow|enable|disable|grant|connect|finish|apply|redeem|renew|restore|"
    r"restart|link|unlink|leave|opt in|opt out|register|skip|activate|buy|checkout)\b", re.I)
BROWSE = re.compile(
    r"(?:(?:open|show|hide|toggle) )?(?:main menu|navigation menu|menu|sidebar|filters?|"
    r"table of contents|categories|more options)|show (?:more|less)|load more|"
    r"(?:next|previous) (?:page|slide|image)|expand|collapse|home|explore|browse|"
    r"play|pause|resume playback|mute|unmute|(?:enter |exit )?full ?screen|"
    r"play (?:video|trailer)|skip intro|next episode|episodes|season [0-9]+|"
    r"skip(?:\s+(?:ad|ads|advertisement|video ad|this ad))?(?:\s+in\s+\d+)?|"
    r"close\s+(?:ad|advertisement)|not now|maybe later|no thanks|dismiss", re.I)


def public_name(host):
    return (len(host) <= 253 and HOST.fullmatch(host) and not host.endswith(
        (".local", ".internal", ".localhost", ".home", ".lan", ".onion"))
        and "xn--" not in host)


def search_update(before, after, value):
    """Accept only the exact query just entered on the same verified route."""
    if not value or not origin(before) or origin(before) != origin(after):
        return False
    a, b = urlsplit(before), urlsplit(after)
    if a.path != b.path or a.fragment != b.fragment:
        return False
    try:
        old = parse_qsl(a.query, keep_blank_values=True, max_num_fields=40)
        new = parse_qsl(b.query, keep_blank_values=True, max_num_fields=40)
    except ValueError:
        return False
    for i,(key,term) in enumerate(new):
        if (term == value and re.fullmatch(r"q|query|search|search[_-]?(?:term|query|text)|keyword",key,re.I)
                and sum(k==key for k,_ in new)==1 and old==new[:i]+new[i+1:]):
            return True
    return False


def origin(url):
    """Return a normalized exact host only for standard HTTPS origins."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme == "https" and parts.netloc.lower() == host and public_name(host)
                and url.isascii() and not re.search(r'[\s\\<>"\x00-\x1f]', url)):
            return host
    except ValueError:
        pass
    return ""


@dataclass(frozen=True)
class Target:
    """Local, short-lived identity of a Chrome control under the pointer."""
    role: str
    label: str
    rid: tuple
    page: str
    href: str = ""
    picker: str = ""


@dataclass(frozen=True)
class Entry:
    """Proof of the last verified insertion. Never sent to Gemini."""
    handle: int
    rid: tuple
    page: str
    value: str
    kind: str


@dataclass(frozen=True)
class Rule:
    key: str
    mode: str
    detail: str = ""
    eligible: bool = True


class Policy:
    def __init__(self, choices=None, sites=""):
        if choices is None:
            choices = {}
        if not isinstance(choices, dict) or not isinstance(sites, str):
            raise Refused("Check your permission settings.")
        self.modes = DEFAULTS.copy()
        for key, value in choices.items():
            if key not in LABELS or value not in ("allow", "ask", "block") or (
                    key in MANUAL and value == "allow"):
                raise Refused("Invalid permission setting.")
            self.modes[key] = value
        self.sites = frozenset(item.strip().lower() for item in sites.split(",") if item.strip())
        if len(self.sites) > 20 or any(not public_name(site) for site in self.sites):
            raise Refused("Enter up to 20 exact chat domains without https://, paths or wildcards.")
        if not self.sites and any(self.modes[k] == "allow" for k in ("compose", "send")):
            raise Refused("Add a trusted chat domain before allowing automatic chat.")

    def rule(self, key, eligible=True, detail=""):
        mode = self.modes[key]
        if not eligible and mode != "block":
            mode = self.modes["other"]
        return Rule(key, mode, detail, eligible)

    def gesture(self, action, *, labels="", explorer=False):
        """Apply dashboard blocks first, then check for a potential deletion."""
        keyboard = action["action"]=="shortcut"
        key = "windows" if keyboard else "clicks"
        rule = self.rule(key)
        if rule.mode=="block":
            return rule
        keys = set(action.get("value","").split("+")) if keyboard else set()
        ctrl = bool(keys & {"ctrl","ctrlleft","ctrlright"})
        if "enter" in keys and self.modes["send"]=="block":
            return self.rule("send")
        if (keys & {"delete","backspace"} or (explorer and ctrl and "d" in keys)
                or DELETION.search(labels+" "+action.get("reason",""))
                or (not keyboard and "recycle bin" in labels.casefold())):
            return Rule("other","ask","Possible deletion · "+(action.get("value","") if keyboard else labels[:80]))
        return rule

    def navigation(self, url, label=""):
        host = origin(url)
        if not host:
            return self.rule("navigate", False, "Unverified destination")
        parts = urlsplit(url)
        # Arbitrary links may perform state changes even through a GET request.
        simple = (parts.path in ("", "/") or
                  (host in self.sites and re.fullmatch(r"/[a-zA-Z]{1,24}/?", parts.path)))
        ok = (simple and not parts.query and not parts.fragment and
              not RISK.search(unquote(parts.path) + " " + label))
        return self.rule("navigate", bool(ok), host)

    def pointer(self, rule, label, url, reason="", page=""):
        """Apply the dashboard's click preference only to verified page targets."""
        if rule.mode == "block" or self.modes["clicks"] == "block":
            return rule if rule.mode == "block" else self.rule("clicks")
        evidence = " ".join((label, unquote(url), reason))
        if DELETION.search(evidence) or (page and DELETION.search(unquote(urlsplit(page).path))):
            return self.rule("other", detail="Possible deletion · " + label[:80])
        if self.modes["clicks"] != "allow" or rule.key not in ("other", "navigate"):
            return rule
        if not origin(url) or (page and not origin(page)):
            return rule
        if rule.key == "navigate" and self.modes["navigate"] != "allow":
            return rule
        return self.rule("clicks", detail=origin(url))

    def visible_click(self, label, destination, reason, previous=None):
        if self.modes["clicks"]=="block":
            return self.rule("clicks")
        if previous and previous.mode=="block":
            return previous
        if DELETION.search(" ".join((label,unquote(destination),reason))):
            return Rule("other","ask","Possible deletion · "+label[:80])
        return Rule("clicks","allow")

    @staticmethod
    def matches(entry, handle, field):
        return bool(entry and field and entry.handle == handle and entry.rid == field[1]
                    and entry.value == field[3] and (entry.page == field[2] or (
                        entry.kind=="search" and search_update(entry.page,field[2],entry.value))))

    def keyboard(self, action, handle, field, entry, button=None, *, opened_search=False):
        """Only an unchanged, single-use insertion can be submitted automatically."""
        typing = action["action"] == "type"
        label = field[0] if field else ""
        if label == "Browser address bar":
            return self.rule("navigate", False, "Address bar input")
        matched = not typing and self.matches(entry, handle, field)
        if matched:
            kind = entry.kind
        elif (opened_search or SEARCH.search(label)) and not CHAT.search(label):
            kind = "search"
        elif CHAT.search(label) or (button and button.startswith("send")):
            kind = "compose"
        elif button and button.startswith("search"):
            kind = "search"
        elif not typing and entry:
            kind = entry.kind
        else:
            return self.rule("other")
        key = "send" if kind == "compose" and not typing else kind
        page = field[2] if field else ""
        host = origin(page)
        text = action.get("value", "") if typing else (field[3] if field else "")
        # A word in a search query or a dataset slug isn't an instruction to
        # operate a button. Keep the sensitive-field and secret checks.
        route = unquote(urlsplit(page).path)
        ordinary_search = kind == "search" and SEARCH.search(label) and not CHAT.search(label)
        # A message saying "Confirmed, Thursday at 4" is not a Confirm button.
        # Apply action vocabulary to controls, and content checks to the message.
        safe_text = ((ordinary_search or kind=="compose") and not SENSITIVE_TEXT.search(text)
                     and not DELETION.search(text))
        ok = bool(field and host and field[1] and (kind == "search" or host in self.sites)
                  and not RISK.search(label) and (ordinary_search or not RISK.search(route))
                  and text.strip() and len(text) <= 500 and text.isprintable()
                  and not PRIVATE.search(text) and (safe_text or not (RISK.search(text) or SENSITIVE_TEXT.search(text))))
        if typing:
            ok = ok and field[3] == ""
        else:
            ok = ok and matched
            if key == "search" and CHAT.search(label):
                ok = False
                if self.modes["send"] == "block":
                    return self.rule("send", False, host)
            if button:
                ok = ok and ((button.startswith("send") and key == "send")
                             or (button.startswith("search") and key == "search"))
        return self.rule(key, ok, host or "Unverified field")

    def click(self, target, handle, field, entry):
        if not target:
            return self.rule("other")
        label = " ".join(target.label.split()).lower()
        host = origin(target.page)
        if target.role == "Hyperlink":
            return self.navigation(target.href, label)
        if target.role in ("Edit", "ComboBox"):
            return self.rule("focus", bool(host and not RISK.search(label)), host)
        if target.role in ("Button","TabItem","MenuItem","Image") and SEARCH_OPEN.fullmatch(label):
            # Opening a search panel has no query to submit. A populated search
            # field still needs a verified insertion before a submit button.
            if target.role == "TabItem" or (entry is None and (not field or not field[3])):
                return self.rule("search", bool(host and target.rid), host)
        if target.role in ("Button", "Image", "MenuItem", "ListItem", "RadioButton", "TabItem") or (
                target.role == "Text" and target.picker):
            in_picker = PICKER.fullmatch(target.picker) and re.fullmatch(r"[\w .’'\-]{1,48}", label)
            if PROFILE.fullmatch(label) or PROFILE_CHOICE.fullmatch(label) or PICKER.fullmatch(label) or in_picker:
                safe = (host and target.rid and not RISK.search(label + " " + unquote(urlsplit(target.page).path))
                        and not PROFILE_ACTION.search(label))
                return self.rule("profile", bool(safe), host)
        if target.role in ("Button", "MenuItem", "TabItem") and BROWSE.fullmatch(label):
            return self.rule("browse", bool(host and target.rid and not RISK.search(
                unquote(urlsplit(target.page).path))), host)
        if target.role in ("Button", "MenuItem", "RadioButton", "CheckBox") and CAPTION.fullmatch(label):
            return self.rule("captions", bool(host), host)
        if target.role == "Button" and (SEND.fullmatch(label) or label in ("search", "search button")):
            if not field or field[2] != target.page or not host:
                return self.rule("send" if label.startswith("send") else "search", False, host)
            if (label.startswith("send") and self.modes["send"] == "block"
                    or label.startswith("search") and self.modes["search"] == "block"):
                return self.rule("send" if label.startswith("send") else "search", False, host)
            return self.keyboard({"action": "enter"}, handle, field, entry, label)
        return self.rule("other", detail=host)
