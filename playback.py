"""Task-local playback evidence. Never infer a selection from an attempted click."""
import ctypes
from functools import lru_cache
import locale
import re


@lru_cache(maxsize=1)
def languages():
    """Use the OS language catalogue, independent of player and service."""
    result = set()
    buf = ctypes.create_unicode_buffer(128)
    for lcid in locale.windows_locale:
        if ctypes.windll.kernel32.GetLocaleInfoW(lcid, 0x1001, buf, len(buf)):
            result.add(buf.value.partition(" (")[0].casefold())
    return result


OFF = re.compile(r"\b(?:(?:without|no|disable|turn off|switch off) (?:any )?(?:closed )?(?:captions?|subtitles?|cc)|(?:captions?|subtitles?|cc) (?:turned )?off)\b",re.I)
CAP = re.compile(r"(?:closed )?(?:captions?|subtitles?|cc)",re.I)
PLAY = re.compile(r"\b(?:play|watch|resume|playing|audio|subtitles?|captions?)\b",re.I)
PAUSE = re.compile(r"pause(?: (?:video|playback|movie))?(?: \([a-z]\))?",re.I)
MARK = re.compile(r"^(?:(?:check(?:mark)?|tick|selected) icon|[✓✔])\s+|\s+(?:[✓✔]|check(?:mark)? icon)$",re.I)


def option_label(label):
    return MARK.sub("",label.strip()).strip()


def language(label):
    name = re.sub(r"\s*(?:\(.*\)|\[cc\]|✓|✔|·.*)$","",option_label(label).casefold()).strip()
    name = re.sub(r"^(?:audio|language)[: ]+| (?:audio|selected|original)$","",name).strip()
    return name if name in languages() else ""


def associate_options(rows, headings):
    """Bind detached checkmark images to a unique option on their own row.
    Use explicit headings or two distinct choice columns in a combined menu.
    Positions here and in the model context are normalized to 0..1000.
    """
    markers = [r for r in rows if r["role"]=="Image" and re.fullmatch(
        r"(?:(?:check(?:mark)?|tick|selected)(?: icon)?|[✓✔])",r["label"],re.I)]
    choices = [r for r in rows if r["role"] in ("Button","MenuItem","ListItem","RadioButton")
               and (language(r["label"]) or option_label(r["label"]).casefold() in ("off","none"))]
    # Some menus flatten both headings into their parent accessible name.
    # Identify the caption column by Off plus a CC label or shared language,
    # independent of the order and position of the two groups.
    if not headings and any(re.search(r"\baudio\b",r["label"],re.I) and CAP.search(r["label"])
                            for r in rows):
        columns = []
        for choice in sorted(choices,key=lambda r:r["x"]):
            if not columns or choice["x"]-columns[-1][0]["x"]>55:
                columns.append([])
            columns[-1].append(choice)
        if len(columns)==2 and columns[1][0]["x"]-columns[0][-1]["x"]>45:
            for captions,audio in (columns,columns[::-1]):
                if not any(option_label(r["label"]).casefold() in ("off","none") for r in captions):
                    continue
                names = {language(r["label"]) for r in audio}
                if ("" in names or len(names)<2 or not any(
                        language(r["label"]) in names or "[cc]" in r["label"].casefold() for r in captions)):
                    continue
                for r in captions:
                    r.setdefault("setting","captions")
                for r in audio:
                    r.setdefault("setting","audio")
                break
    for row in choices:
        if row.get("setting"):
            continue
        eligible = [(abs(row["x"]-x),key) for x,y,key in headings
                    if 0<row["y"]-y<465 and abs(row["x"]-x)<230]
        if {key for _,key in eligible}=={"audio","captions"}:
            eligible.sort()
            closest,key = eligible[0]
            if closest<85 and all(dx-closest>20 for dx,k in eligible if k!=key):
                row["setting"] = key
    for mark in markers:
        candidates = [r for r in choices if r.get("setting") and abs(r["y"]-mark["y"])<=11
                      and abs(r["x"]-mark["x"])<=65]
        if len(candidates)==1:
            row = candidates[0]
            if not any(k in row for k in ("checked","selected","pressed")):
                row["checked"] = True
                row["indicator"] = "adjacent checkmark"


class Playback:
    def __init__(self):
        self.scope = None
        self.wanted = ""
        self.subtitle_language = ""
        self.no_captions = False
        self.playing = self.captions = self.audio = False
        self.tried = set()
        self.options = []
        self.conflicts = 0

    def observe(self, request, view, rows):
        if not request or not PLAY.search(request):
            return {}
        if self.scope != (view.window,view.title):
            self.__init__()
            self.scope = (view.window,view.title)
        names = set(re.findall(r"\b[\w-]+\b",request.casefold())) & languages()
        captions = {name for name in names if re.search(
            rf"\b(?:{re.escape(name)}\s+(?:subtitles?|captions?)|(?:subtitles?|captions?)\s+(?:in\s+)?{re.escape(name)})\b",request,re.I)}
        self.subtitle_language = next(iter(captions)) if len(captions)==1 else ""
        audio = names - captions
        self.wanted = next(iter(audio)) if len(audio)==1 else ""
        self.no_captions = bool(OFF.search(request))
        if not (self.wanted or self.no_captions or self.subtitle_language):
            return {}
        if any(PAUSE.fullmatch(r["label"]) and not r.get("disabled") for r in rows):
            self.playing = True
        elif any(r["label"].casefold() in ("play","resume","watch now","play video") for r in rows):
            self.playing = False
        self.options = [row for row in rows if row.get("setting")]
        for row in rows:
            label = option_label(row["label"]).casefold()
            selected = next((row[k] for k in ("checked","selected","pressed") if k in row),None)
            group = row.get("setting","")
            lang = language(label)
            if self.subtitle_language and group=="captions" and selected:
                self.captions = lang == self.subtitle_language
            if self.wanted and lang and group != "captions":
                if lang == self.wanted and selected is not None and (group=="audio" or not (self.no_captions or self.subtitle_language)):
                    self.audio = selected
                if group=="audio" and selected and lang != self.wanted:
                    self.audio = False
            if self.no_captions:
                if group=="captions" and selected:
                    self.captions = label in ("off","none")
                if CAP.fullmatch(label) and selected is not None:
                    self.captions = not selected
                if re.fullmatch(CAP.pattern+r"[: ]+off",label) and selected is not False:
                    self.captions = True
                if re.fullmatch(CAP.pattern+r"[: ]+on",label) and selected is not False:
                    self.captions = False
        progress = {"playback_observed":self.playing, "attempted_options":sorted(self.tried)}
        if self.wanted:
            progress.update(requested_audio=self.wanted,audio_confirmed=self.audio)
        if self.no_captions:
            progress.update(captions_off_confirmed=self.captions)
        elif self.subtitle_language:
            progress.update(requested_subtitles=self.subtitle_language,subtitles_confirmed=self.captions)
        progress["next"] = ("Settings and playback observed. Verify title and remaining goals, then call done. Do not click again."
                            if self.ready() else "False means unverified. Check visible evidence. Never test a different language. "
                            "Do not reselect a setting. If you cannot verify, report the uncertainty using ask.")
        return progress

    def ready(self):
        return bool(self.playing and (self.wanted or self.no_captions or self.subtitle_language)
                    and (not self.wanted or self.audio)
                    and (not (self.no_captions or self.subtitle_language) or self.captions))

    def guard(self, view, target, point=None):
        if not target or self.scope != (view.window,view.title):
            return ""
        name = option_label(target.label).casefold()
        lang = language(name)
        if point and self.subtitle_language and lang:
            groups = {r["setting"] for r in self.options if language(r["label"])==lang
                      and abs(r["x"]-point["x"])<26 and abs(r["y"]-point["y"])<18}
            if groups=={"captions"}:
                if lang!=self.subtitle_language or self.captions:
                    return "Keep the requested subtitle language. Check the remaining settings."
                return ""
            if not groups and lang==self.subtitle_language and lang!=self.wanted:
                return "Locate the subtitle column before selecting this language."
        if point and lang and self.no_captions and any(
                r["setting"]=="captions" and language(r["label"])==lang
                and abs(r["x"]-point["x"])<26 and abs(r["y"]-point["y"])<18 for r in self.options):
            return "That option enables subtitles, not audio. Leave captions off."
        if lang and self.wanted and target.role not in ("Edit","Hyperlink"):
            if lang != self.wanted:
                return "That language conflicts with the request. Do not change to an alternative."
            if self.audio or lang in self.tried:
                return "Requested language already selected or tried. Verify it without selecting again."
        if self.no_captions and self.captions and (CAP.fullmatch(name) or name in ("off","captions off")):
            return "Captions already verified off."
        if self.ready() and (PAUSE.fullmatch(name) or target.role=="Document"):
            return "Playback and requested settings already observed. Do not toggle playback."
        return ""

    def record(self, view, target):
        if target and self.scope == (view.window,view.title) and self.wanted and language(target.label)==self.wanted:
            self.tried.add(self.wanted)
