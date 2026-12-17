"""Media libraries: folders (in Docker: mounted volumes) whose files clients can browse and play.

Paths that leave the API are always relative to a library root; `resolve()` maps them back and
refuses anything that escapes the root (.., symlinks pointing outside)."""
import os
import threading

AUDIO_EXT = {".mp3", ".flac", ".wav", ".ogg", ".opus", ".m4a", ".aac", ".aif", ".aiff", ".wma", ".alac", ".mka"}
VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".mxf", ".flv"}
PLAYLIST_EXT = {".m3u", ".m3u8"}


def media_kind(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in AUDIO_EXT:
        return "audio"
    if ext in VIDEO_EXT:
        return "video"
    if ext in PLAYLIST_EXT:
        return "playlist"
    return None


def autodetect(base="/media"):
    """Each sub-folder of `base` is a library (the Docker image mounts shares there)."""
    libs = []
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            p = os.path.join(base, name)
            if os.path.isdir(p) and not name.startswith("."):
                libs.append({"name": name, "path": p})
    return libs


class Library:
    def __init__(self, config):
        self.cfg = config
        self._cache = {}
        self._lock = threading.Lock()

    def libraries(self):
        """[{name, path}] - configured ones, plus /media/* when ST2110_MEDIA_DIR/autodetect is on."""
        libs = list(self.cfg.data.get("libraries") or [])
        auto = os.environ.get("ST2110_MEDIA_DIR")
        if auto:
            have = {lib["path"] for lib in libs}
            libs += [lib for lib in autodetect(auto) if lib["path"] not in have]
        seen, out = set(), []
        for lib in libs:
            name = lib.get("name") or os.path.basename(lib["path"].rstrip("/")) or lib["path"]
            base, n = name, 2
            while name in seen:
                name, n = f"{base} {n}", n + 1
            seen.add(name)
            out.append({"name": name, "path": lib["path"], "available": os.path.isdir(lib["path"])})
        return out

    def _root(self, lib_name):
        for lib in self.libraries():
            if lib["name"] == lib_name:
                return os.path.realpath(lib["path"])
        raise KeyError(f"no library named {lib_name!r}")

    def resolve(self, lib_name, rel=""):
        """Absolute path of `rel` inside a library; ValueError if it escapes the root."""
        root = self._root(lib_name)
        rel = (rel or "").lstrip("/")
        p = os.path.realpath(os.path.join(root, rel))
        if p != root and not p.startswith(root + os.sep):
            raise ValueError("path is outside the library")
        return p

    def browse(self, lib_name, rel=""):
        """{path, parent, dirs:[{name,path}], files:[{name,path,kind,size}]} for a folder."""
        p = self.resolve(lib_name, rel)
        if not os.path.isdir(p):
            raise FileNotFoundError(rel)
        root = self._root(lib_name)
        dirs, files = [], []
        with os.scandir(p) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                relp = os.path.relpath(e.path, root)
                try:
                    if e.is_dir():
                        dirs.append({"name": e.name, "path": relp})
                    else:
                        kind = media_kind(e.name)
                        if kind:
                            files.append({"name": e.name, "path": relp, "kind": kind, "size": e.stat().st_size})
                except OSError:
                    continue
        key = lambda x: x["name"].lower()  # noqa: E731
        here = os.path.relpath(p, root)
        here = "" if here == "." else here
        parent = None if not here else ("" if os.path.dirname(here) == "" else os.path.dirname(here))
        return {"library": lib_name, "path": here, "parent": parent,
                "dirs": sorted(dirs, key=key), "files": sorted(files, key=key)}

    def items(self, lib_name, rel, recursive=True, kinds=("audio", "video"), limit=5000):
        """Queue items for a file, folder (recursive) or .m3u playlist."""
        p = self.resolve(lib_name, rel)
        root = self._root(lib_name)
        out = []

        def add(path):
            kind = media_kind(path)
            if kind in kinds:
                out.append({"path": path, "title": os.path.splitext(os.path.basename(path))[0],
                            "library": lib_name, "rel": os.path.relpath(path, root), "kind": kind})

        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")) if recursive else []
                for f in sorted(filenames, key=str.lower):
                    if not f.startswith("."):
                        add(os.path.join(dirpath, f))
                    if len(out) >= limit:
                        return out
        elif media_kind(p) == "playlist":
            out += self._playlist(p, root, lib_name, kinds)
        elif os.path.isfile(p):
            add(p)
        else:
            raise FileNotFoundError(rel)
        return out[:limit]

    def _playlist(self, path, root, lib_name, kinds):
        out = []
        base = os.path.dirname(path)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return out
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            p = os.path.realpath(os.path.join(base, line))
            if (p == root or p.startswith(root + os.sep)) and os.path.isfile(p) and media_kind(p) in kinds:
                out.append({"path": p, "title": os.path.splitext(os.path.basename(p))[0],
                            "library": lib_name, "rel": os.path.relpath(p, root), "kind": media_kind(p)})
        return out

    def search(self, query, limit=200):
        """Case-insensitive file-name search across all libraries."""
        q = query.lower().strip()
        res = []
        if not q:
            return res
        for lib in self.libraries():
            if not lib["available"]:
                continue
            root = os.path.realpath(lib["path"])
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for f in filenames:
                    if q in f.lower() and media_kind(f) in ("audio", "video"):
                        full = os.path.join(dirpath, f)
                        res.append({"library": lib["name"], "path": os.path.relpath(full, root),
                                    "name": f, "kind": media_kind(f)})
                        if len(res) >= limit:
                            return res
        return res
