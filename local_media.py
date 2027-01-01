"""Narrow, request-bound video search. No arbitrary path, URL or shell actions."""
import os
from pathlib import Path
import re
import subprocess
import winreg

from controls import Refused

VIDEO = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v", ".mpg", ".mpeg"}
QUERY_FILLER = {"video","videos","file","downloads","folder","episode","play","open","season",
                "in","the","a","of","my","to","find","watch","and","from","for","vlc"}


FOLDERS = {
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
}


def shell_folder(name):
    """Resolve known Windows folders, including OneDrive-redirected Desktop."""
    guid = FOLDERS.get(name)
    if guid:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                value = winreg.QueryValueEx(key, guid)[0]
                path = Path(os.path.expandvars(value))
                if path.is_dir():
                    return path
        except OSError:
            pass
    fallback = Path.home() / name.capitalize()
    if fallback.is_dir():
        return fallback
    # OneDrive commonly redirects Desktop and Documents without the registry value.
    for base in (Path.home() / "OneDrive", Path.home()):
        candidate = base / name.capitalize()
        if candidate.is_dir():
            return candidate
    return Path.home() / "Downloads" if name == "downloads" else fallback


def downloads():
    return shell_folder("downloads")


def desktop():
    return shell_folder("desktop")


def videos():
    return shell_folder("videos")


def safe(path):
    # FILE_ATTRIBUTE_REPARSE_POINT includes junctions and symbolic links.
    return not (path.stat(follow_symlinks=False).st_file_attributes & 0x400)


def vlc_path():
    candidates = []
    for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.getenv(base):
            root = Path(os.environ[base])
            candidates += [root / "VideoLAN/VLC/vlc.exe", root / "Programs/VideoLAN/VLC/vlc.exe"]
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\vlc.exe") as key:
            candidates.append(Path(winreg.QueryValueEx(key, "")[0].strip('"')))
    except OSError:
        pass
    for candidate in candidates:
        try:
            if candidate.is_file() and safe(candidate):
                return candidate
        except OSError:
            continue
    return None


def tokens(text):
    return set(re.findall(r"[^\W_]+",text.casefold()))


def episode_number(request):
    match = re.search(r"\b(?:episode|ep)\s*(\d{1,3})\b",request,re.I)
    if match:
        return int(match[1])
    match = re.search(r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,3})(?!\d)",request,re.I)
    return int(match[2]) if match else None


def episode_matches(path, episode, season=None):
    if episode is None:
        return True
    marker = re.search(r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,3})(?!\d)"
                       r"|(?<!\d)(\d{1,3})x(\d{1,3})(?!\d)",path.stem,re.I)
    if marker:
        number, selected = (int(n) for n in marker.groups() if n is not None)
        return selected==episode and (season is None or season==number)
    marker = re.search(r"\b(?:episode|ep|e)[ ._-]*(\d{1,3})(?!\d)",path.stem.replace("_"," "),re.I)
    if not marker or int(marker[1])!=episode:
        return False
    if season is None:
        return True
    return any(re.search(rf"\bseason[ ._-]*0*{season}\b",part,re.I) for part in path.parts[:-1])


class Library:
    def __init__(self):
        self.results = {}
        self.opened = False
        self.searched = set()

    def find(self, query, request, check):
        request_words = tokens(request)
        paths = set(re.findall(r'"([A-Za-z]:\\[^"\r\n]+)"',request))
        if len(paths)>1:
            raise Refused("Specify one local folder for the video search.")
        words = tokens(re.sub(r"\b(?:episode|season)\s+\d+\b|\bin\s+vlc\b"," ",query,flags=re.I)) - QUERY_FILLER
        if (not (paths or request_words & {"downloads","videos","vlc","local","folder","file",
                                            "desktop","pc","computer"})
                or not words or not words <= request_words
                or len(query)>95 or not re.fullmatch(r"[\w .’'-]+",query)):
            raise Refused("Search with the video or series title from the request.")
        if paths:
            root = Path(next(iter(paths)))
            if not root.is_dir() or not safe(root) or root.resolve()!=root.absolute():
                raise Refused("The specified local folder is unavailable or redirects elsewhere.")
            roots = (root,)
        else:
            chosen = []
            if "videos" in request_words and "downloads" not in request_words and "desktop" not in request_words:
                chosen.append(videos())
            if "downloads" in request_words:
                chosen.append(downloads())
            if "desktop" in request_words:
                chosen.append(desktop())
            roots = tuple(dict.fromkeys(chosen)) if chosen else tuple(
                dict.fromkeys((desktop(), downloads(), videos())))
        key = (frozenset(words), tuple(str(r).casefold() for r in roots))
        if key in self.searched:
            raise Refused("This title has already been checked in that folder. Use a matching result, "
                          "check another folder such as desktop or ask for the filename.")
        if len(self.searched)>=3:
            raise Refused("Local search limit reached. Use a matching result or ask for the folder or filename.")
        self.searched.add(key)
        season = re.search(r"\bseason\s+(\d{1,3})\b",request,re.I)
        episode = episode_number(request)
        selected_season = int(season[1]) if season else None
        names = {}
        searched = []
        for root in dict.fromkeys(roots):
            if len(self.results)>=100:
                break
            if not str(root.drive).startswith("\\") and root.is_dir() and safe(root):
                searched.append(root.name)
                for ref, name in self.find_in(root,words,check,episode,selected_season).items():
                    names[ref] = f"{root.name} · {name}"
        self.last_folders = searched
        return names

    def find_in(self, root, words, check, episode=None, season=None):
        budget = 4000
        names = {}
        for folder, dirs, files in os.walk(root,followlinks=False):
            check()
            current = Path(folder)
            depth = len(current.relative_to(root).parts)
            children = []
            for directory in dirs[:budget] if depth<5 else ():
                try:
                    if safe(current/directory):
                        children.append(directory)
                except OSError:
                    continue
            dirs[:] = children
            budget -= len(dirs)
            for name in files[:budget]:
                check()
                budget -= 1
                file = current / name
                if (file.suffix.lower() not in VIDEO or not words <= tokens(str(file.relative_to(root)))
                        or not episode_matches(file,episode,season)):
                    continue
                try:
                    if not safe(file) or not file.is_file():
                        continue
                    stat = file.stat()
                except OSError:
                    continue
                if any(record[1]==file for record in self.results.values()):
                    continue
                ref = f"M{len(self.results)+1}"
                self.results[ref] = (root,file,stat.st_ino,stat.st_mtime_ns,stat.st_size)
                names[ref] = str(file.relative_to(root))[:240]
                if len(self.results)>=100:
                    break
            if budget<=0 or len(self.results)>=100:
                break
        return names

    def play(self, value, request, check):
        match = re.fullmatch(r"(M\d{1,3})(?: ([a-z]{2,3}))?",value)
        if (not match or self.opened or match[1] not in self.results or
                not re.search(r"\b(play|watch|open|start)\b",request,re.I)):
            raise Refused("Select one requested video from this task's local matches.")
        root, file, inode, stamp, size = self.results[match[1]]
        if (not file.is_relative_to(root) or file.suffix.lower() not in VIDEO or
                not all(safe(p) for p in (file,*file.parents) if p.is_relative_to(root))
                or not file.resolve(strict=True).is_relative_to(root.resolve(strict=True))):
            raise Refused("The local video folder changed.")
        stat = file.stat()
        if (stat.st_ino,stat.st_mtime_ns,stat.st_size)!=(inode,stamp,size):
            raise Refused("Video changed. Search again.")
        player = vlc_path()
        if not player:
            raise Refused("VLC is required to open local videos. Install VLC or open the file in Explorer.")
        args = [str(player),"--no-one-instance"]
        if match[2]:
            args.append("--audio-language="+match[2])
        check()
        subprocess.Popen([*args,str(file)])
        self.opened = True
        result = f"Launched VLC with {file.name}. Playback has not been verified."
        if match[2]:
            result += " The requested audio preference was passed to VLC and is not verified."
        return result
