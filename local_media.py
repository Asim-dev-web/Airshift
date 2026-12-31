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


def downloads():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value = winreg.QueryValueEx(key,"{374DE290-123F-4565-9164-39C4925E467B}")[0]
            return Path(os.path.expandvars(value))
    except OSError:
        return Path.home() / "Downloads"


def safe(path):
    # FILE_ATTRIBUTE_REPARSE_POINT includes junctions and symbolic links.
    return not (path.stat(follow_symlinks=False).st_file_attributes & 0x400)


def tokens(text):
    return set(re.findall(r"[^\W_]+",text.casefold()))


class Library:
    def __init__(self):
        self.results = {}
        self.opened = False

    def find(self, query, request, check):
        self.results.clear()
        request_words = tokens(request)
        paths = set(re.findall(r'"([A-Za-z]:\\[^"\r\n]+)"',request))
        if len(paths)>1:
            raise Refused("Specify one local folder for the video search.")
        words = tokens(re.sub(r"\b(?:episode|season)\s+\d+\b|\bin\s+vlc\b"," ",query,flags=re.I))
        if (not (paths or request_words & {"downloads","videos","vlc","local","folder","file"})
                or not words - QUERY_FILLER or not words <= request_words
                or len(query)>95 or not re.fullmatch(r"[\w .’'-]+",query)):
            raise Refused("Search with the video or series title from the request.")
        if paths:
            root = Path(next(iter(paths)))
            if not root.is_dir() or not safe(root) or root.resolve()!=root.absolute():
                raise Refused("The specified local folder is unavailable or redirects elsewhere.")
            roots = (root,)
        elif "videos" in request_words and "downloads" not in request_words:
            roots = (Path.home()/"Videos",)
        else:
            roots = (downloads(),) if "downloads" in request_words else (downloads(),Path.home()/"Videos")
        names = {}
        for root in dict.fromkeys(roots):
            if len(self.results)>=100:
                break
            if not root.drive.startswith("\\") and root.is_dir() and safe(root):
                names.update(self.find_in(root,words,check))
        return names

    def find_in(self, root, words, check):
        budget = 4000
        names = {}
        for folder, dirs, files in os.walk(root,followlinks=False):
            check()
            current = Path(folder)
            depth = len(current.relative_to(root).parts)
            dirs[:] = [d for d in dirs[:budget] if depth<5 and safe(current/d)]
            budget -= len(dirs)
            for name in files[:budget]:
                check()
                budget -= 1
                file = current / name
                if file.suffix.lower() not in VIDEO or not words <= tokens(str(file.relative_to(root))):
                    continue
                if not safe(file) or not file.is_file():
                    continue
                stat = file.stat()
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
        player = Path(os.environ["ProgramFiles"]) / "VideoLAN/VLC/vlc.exe"
        if not player.is_file():
            raise Refused("VLC is required to open local videos.")
        args = [str(player),"--no-one-instance"]
        if match[2]:
            args.append("--audio-language="+match[2])
        check()
        subprocess.Popen([*args,str(file)])
        self.opened = True
        return "Launched VLC with the selected file. Verify playback. Audio preference requested only, not verified."
