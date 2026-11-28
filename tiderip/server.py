"""
TideRip web server - the browser version of TideRip for Unraid / Docker.

Local network only: every request is checked against private address ranges (your LAN and
WireGuard), so the app refuses connections from the internet even if a port is forwarded.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
import queue

from aiohttp import web

from . import core as C
from . import __version__

log = logging.getLogger("tiderip")
WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
MUSIC_DIR = os.environ.get("TIDERIP_MUSIC_DIR", "/music")
PORT = int(os.environ.get("TIDERIP_PORT", "8686"))
PASSWORD = os.environ.get("TIDERIP_PASSWORD", "")
TRUST_PROXY = os.environ.get("TIDERIP_TRUST_PROXY", "").lower() in ("1", "true", "yes")
DEFAULT_NETS = ("127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16,"
                "::1/128,fc00::/7,fe80::/10")
ALLOWED_NETS = [ipaddress.ip_network(n.strip(), strict=False)
                for n in os.environ.get("TIDERIP_ALLOWED_NETWORKS", DEFAULT_NETS).split(",") if n.strip()]
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("TIDERIP_ALLOWED_HOSTS", "").split(",") if h.strip()}
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain")


# ======================================================================================
# Local-network gate
# ======================================================================================
def _ip_allowed(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in n for n in ALLOWED_NETS if n.version == ip.version)


def _host_allowed(host: str) -> bool:
    """Blocks DNS-rebinding: a web page on the internet can't drive TideRip through your browser."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        host = host[1:host.find("]")]
    elif host.count(":") == 1:
        host = host.split(":")[0]
    if not host:
        return False
    if host in EXTRA_HOSTS or host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return "." not in host or host.endswith(LOCAL_SUFFIXES)


def _auth_token() -> str:
    secret_path = os.path.join(C.APP_DIR, ".tiderip_secret")
    try:
        with open(secret_path) as f:
            secret = f.read().strip()
    except OSError:
        secret = secrets.token_hex(32)
        os.makedirs(C.APP_DIR, exist_ok=True)
        with open(secret_path, "w") as f:
            f.write(secret)
    return hmac.new(secret.encode(), PASSWORD.encode(), hashlib.sha256).hexdigest()


@web.middleware
async def guard(request: web.Request, handler):
    peer = request.remote or ""
    chain = [peer]
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        hops = [h.strip() for h in fwd.split(",") if h.strip()]
        chain += hops  # a reverse proxy in front must not smuggle in internet clients
    if not all(_ip_allowed(ip) for ip in chain) and not (TRUST_PROXY and _ip_allowed(peer)):
        log.warning("Refused %s (forwarded for: %s) - not on the local network", peer, fwd or "-")
        return web.Response(status=403, text="TideRip is only available on your local network (or over WireGuard).")
    if not _host_allowed(request.host):
        return web.Response(status=403, text="Open TideRip by the server's IP address or local hostname "
                                             "(or add this hostname to TIDERIP_ALLOWED_HOSTS).")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1].lower() != request.host.lower():
            return web.Response(status=403, text="Cross-site request refused.")
    if PASSWORD and not request.path.startswith(("/login", "/api/auth", "/static/")):
        if not hmac.compare_digest(request.cookies.get("tr_auth", ""), _auth_token()):
            if request.path.startswith("/api/"):
                return web.json_response({"error": "login required"}, status=401)
            raise web.HTTPFound("/login")
    resp = await handler(request)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


# ======================================================================================
# Event bus (server -> browsers via Server-Sent Events)
# ======================================================================================
class Bus:
    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subs: set[asyncio.Queue] = set()

    def publish(self, kind: str, data=None):
        """Thread-safe."""
        if self.loop is None:
            return
        ev = {"type": kind, "data": data}
        try:
            if threading.current_thread() is threading.main_thread() and asyncio.get_event_loop() is self.loop:
                self._push(ev)
                return
        except RuntimeError:
            pass
        self.loop.call_soon_threadsafe(self._push, ev)

    def _push(self, ev):
        for q in list(self.subs):
            if q.qsize() < 2000:
                q.put_nowait(ev)


# ======================================================================================
# Download queue view (mirrors what the desktop app shows per job and per track)
# ======================================================================================
TRACK_TEXT = {
    "waiting": ("Waiting…", "muted"), "preparing": ("Getting track info…", "muted"),
    "queued": ("Waiting for a free slot…", "muted"), "downloading": ("Downloading", "active"),
    "saving": ("Saving & tagging…", "active"), "ok": ("✓ Done", "done"),
    "skipped": ("↷ Already downloaded", "skipped"), "error": ("✗ Failed", "failed"),
    "waiting_retry": ("↻ Will retry shortly…", "skipped"),
    "unavailable": ("Not found on Tidal — will re-check", "skipped"),
    "rechecking": ("Re-checking with Tidal…", "skipped"),
    "unavailable_final": ("✗ Not available on Tidal", "failed"),
    "swapped": ("⇄ Done (another Tidal version)", "done"),
    "have": ("✓ Already in your library", "done"),
}
FINISHED = ("ok", "skipped", "swapped", "unavailable_final", "have")


def job_status_text(status: str) -> tuple[str, str]:
    if status in ("Queued",):
        return "Waiting…", "muted"
    if status == "Downloading…":
        return "Downloading…", "active"
    if status.startswith("Done with"):
        return "⚠ " + status, "skipped"
    if status.startswith("Done"):
        return "✓ " + status, "done"
    if status == "Cancelled":
        return "■ Stopped", "skipped"
    if status.startswith("Unavailable"):
        return "✗ Not streamable on Tidal in your region", "failed"
    if status.startswith("Skipped"):
        return "↷ Already downloaded", "skipped"
    return "✗ " + C.friendly_error(RuntimeError(status.replace("Failed: ", ""))), "failed"


class JobView:
    def __init__(self, job: C.DownloadJob):
        self.job = job
        self.tracks: dict = {}
        self.order: list = []
        self.alias: dict = {}
        self.albums: dict = {}
        self.added = time.time()

    def event(self, kind, args):
        if kind == "tracklist":
            album_id, album_title, tracks = args
            self.albums[album_id] = album_title
            multi = any(v > 1 for _, v, _, _ in tracks)
            for tid, vol, no, title in tracks:
                if tid in self.tracks:
                    continue
                self.tracks[tid] = {"id": tid, "no": f"{vol}-{no:02d}" if multi else f"{no:02d}", "title": title,
                                    "album": album_id, "state": "waiting", "frac": 0.0, "speed": 0.0, "err": ""}
                self.order.append(tid)
        elif kind == "t_alias":
            alt, orig = args
            self.alias[alt] = orig
        elif kind in ("t_state", "t_prog"):
            tid = self.alias.get(args[0], args[0])
            t = self.tracks.get(tid)
            if t is None:
                title = args[2] if kind == "t_state" and len(args) > 2 and args[2] else f"Track {tid}"
                t = self.tracks[tid] = {"id": tid, "no": "", "title": title, "album": None, "state": "waiting",
                                        "frac": 0.0, "speed": 0.0, "err": ""}
                self.order.append(tid)
            if kind == "t_prog":
                _, done, total, speed = args
                t["frac"] = min(1.0, done / total) if total else 0.0
                t["speed"] = speed if t["frac"] < 1 else 0.0
            else:
                state = args[1]
                if state == "ok" and t["state"] == "swapped":
                    state = "swapped"
                t["state"] = state
                if state in ("ok", "swapped", "skipped", "have"):
                    t["frac"], t["speed"] = 1.0, 0.0
                elif state != "downloading":
                    t["speed"] = 0.0
                    if state in ("waiting_retry", "rechecking"):
                        t["frac"] = 0.0
                if state == "error" and len(args) > 2:
                    t["err"] = C.friendly_error(RuntimeError(args[2]))

    def reset_unfinished(self):
        """Anything that was mid-flight starts over (finished songs are kept)."""
        for t in self.tracks.values():
            if t.get("state") not in ("ok", "swapped", "skipped", "unavailable_final", "error", "have"):
                t.update({"state": "waiting", "frac": 0.0, "speed": 0.0})

    def to_disk(self) -> dict:
        j = self.job
        return {"row": j.row, "media_type": j.media_type, "item_id": j.item_id, "label": j.label,
                "status": j.status, "data": j.data, "done_ids": list(j.done_ids), "added": self.added,
                "tracks": self.tracks, "order": self.order, "alias": self.alias, "albums": self.albums}

    @classmethod
    def from_disk(cls, d: dict) -> "JobView":
        job = C.DownloadJob(d["media_type"], str(d["item_id"]), d.get("label", ""), row=d["row"],
                            status=d.get("status", "Queued"), data=d.get("data") or {},
                            done_ids=list(d.get("done_ids") or []))
        jv = cls(job)
        jv.added = d.get("added", time.time())
        jv.tracks, jv.order = d.get("tracks") or {}, d.get("order") or []
        jv.alias, jv.albums = d.get("alias") or {}, d.get("albums") or {}
        return jv

    def to_dict(self):
        j = self.job
        text, tag = job_status_text(j.status)
        tracks = []
        for tid in self.order:
            t = self.tracks[tid]
            st = t["state"]
            if st.startswith("retry"):
                ttext, ttag = f"↻ Retrying (attempt {int(st.split()[1]) + 1} of {C.TRACK_ATTEMPTS})…", "skipped"
            else:
                ttext, ttag = TRACK_TEXT.get(st, (st, "muted"))
            if st == "error" and t["err"]:
                ttext += f": {t['err']}"
            if j.status not in ("Queued", "Downloading…") and st not in FINISHED + ("error",):
                ttext, ttag = ("■ Stopped" if j.status == "Cancelled" else "—"), "muted"
            tracks.append({**t, "text": ttext, "tag": ttag, "album_title": self.albums.get(t["album"], "")})
        total = len(tracks)
        good = sum(1 for t in self.tracks.values() if t["state"] in ("ok", "swapped", "skipped", "have"))
        frac = (sum(1.0 if t["state"] in FINISHED else t["frac"] for t in self.tracks.values()) / total
                if total else (1.0 if tag == "done" else 0.0))
        speed = sum(t["speed"] for t in self.tracks.values())
        d = j.data or {}
        cover = d.get("cover") or (d.get("album") or {}).get("cover") or d.get("picture")
        return {"id": j.row, "label": j.label, "type": j.media_type, "item_id": j.item_id, "status": j.status,
                "text": text, "tag": tag, "tracks": tracks, "total": total, "good": good, "frac": frac,
                "speed": speed, "cover": cover, "round": j.media_type == "artist", "added": self.added}


# ======================================================================================
# The app
# ======================================================================================
class _UiAdapter:
    """What DownloadManager/Backend expect from the desktop UI: post(kind, *args) and call(fn, *args)."""

    def __init__(self, state: "State"):
        self.state = state

    def post(self, kind, *args):
        self.state.loop.call_soon_threadsafe(self.state.on_engine_event, kind, args)

    def call(self, fn, *args):
        self.state.loop.call_soon_threadsafe(fn, *args)


class State:
    def __init__(self, bus: Bus):
        self.bus = bus
        self.loop: asyncio.AbstractEventLoop | None = None
        self.settings = C.load_settings()
        self.settings.setdefault("folder", MUSIC_DIR)
        self.ui = _UiAdapter(self)
        self.backend = C.Backend(self.ui)
        self.backend.find_alternates = self.settings.get("find_alternates", True)
        self.downloads = C.DownloadManager(self.ui, paused=bool(self.settings.get("queue_paused", False)))
        self.deezer = C.Deezer()
        self.backend.deezer = self.deezer      # suggestions / Fill the gaps fall back to Deezer too
        self.page_cache: dict = {}             # Tidal artist/album pages, kept for a day
        self.jobs: dict[str, JobView] = {}
        self._job_n = 0
        self._dirty: set = set()
        self.queued_keys: set = set()
        self.log = collections.deque(maxlen=600)
        self.suggest = self._load_json("suggestions.json", {"for_you": [], "new_hot": [], "at": 0})
        self.suggest_running = False
        self.gaps_lib: dict = {}
        self.gaps_results: dict = self._load_json("gaps_results.json", {})
        self.gaps_cancel = asyncio.Event()
        self.gaps_running = False
        self.gaps_bg = False
        self.login_task = None
        self.lib_cache: dict = {}
        self.gaps_details: dict = {}
        self.genre_running = False
        self._queue_dirty = False

    # ---------- persistence helpers
    @staticmethod
    def _load_json(name, default):
        try:
            with open(os.path.join(C.APP_DIR, name), encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return default

    @staticmethod
    def _save_json(name, data):
        try:
            os.makedirs(C.APP_DIR, exist_ok=True)
            tmp = os.path.join(C.APP_DIR, name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, os.path.join(C.APP_DIR, name))
        except OSError as e:
            log.warning("Couldn't save %s: %s", name, e)

    def save_settings(self):
        C.save_settings(self.settings)

    # ---------- the download queue survives restarts / container updates
    def save_queue(self):
        self._save_json("queue.json", {"n": self._job_n,
                                       "jobs": [jv.to_disk() for jv in sorted(self.jobs.values(), key=lambda v: v.added)]})
        self._queue_dirty = False

    def restore_queue(self):
        saved = self._load_json("queue.json", {})
        resumed = 0
        self._job_n = max(self._job_n, int(saved.get("n", 0)))
        opts = None
        for d in saved.get("jobs", []):
            try:
                jv = JobView.from_disk(d)
            except Exception as e:  # noqa: BLE001
                log.warning("Skipping a saved queue item: %s", e)
                continue
            self.jobs[jv.job.row] = jv
            if jv.job.status in ("Queued", "Downloading…"):
                jv.job.status = "Queued"
                jv.reset_unfinished()
                self.queued_keys.add((jv.job.media_type, jv.job.item_id))
                opts = opts or self.download_opts()
                self.downloads.submit(jv.job, opts)
                resumed += 1
            elif jv.job.status.startswith(("Done", "Skipped")):
                self.queued_keys.add((jv.job.media_type, jv.job.item_id))
        if resumed:
            log.info("Resuming %d queued download(s) from before the restart", resumed)
            o = self.download_opts()
            self.backend.apply_download_settings(o["folder"], o["quality"], o["skip_history"], o["source_subdirs"])

    # ---------- engine events (arrive on the event loop)
    def on_engine_event(self, kind, args):
        if kind == "job_status":
            row, status = args
            jv = self.jobs.get(row)
            if jv is None or jv.job.status == "Removed":
                return
            jv.job.status = status
            if status == "Queued":  # paused: it goes back to the front of the queue
                jv.reset_unfinished()
            if status not in ("Queued", "Downloading…"):
                if status.startswith(("Failed", "Unavailable")) or status == "Cancelled":
                    self.queued_keys.discard((jv.job.media_type, jv.job.item_id))
                text, tag = job_status_text(status)
                self.bus.publish("toast", {"text": f"{text.split(' — ')[0]}: {jv.job.label}", "tag": tag})
            self._dirty.add(row)
        elif kind == "jobevt":
            row, ekind, eargs = args
            jv = self.jobs.get(row)
            if jv:
                jv.event(ekind, eargs)
                self._dirty.add(row)
        elif kind == "titles":
            pass

    async def flush_loop(self):
        last_save = 0.0
        while True:
            await asyncio.sleep(0.3)
            if self._queue_dirty and time.time() - last_save > 2:
                self.save_queue()
                last_save = time.time()
            if self._dirty:
                self._queue_dirty = True
                rows, self._dirty = self._dirty, set()
                cur = self.downloads.current.row if self.downloads.current else None
                for r in rows:
                    if r in self.jobs:
                        self.bus.publish("job", self.jobs[r].to_dict())
                self.bus.publish("current", cur)

    def log_pump(self):
        """Thread: move log lines from the engine into the ring buffer and out to browsers."""
        while True:
            line = C._LOG_QUEUE.get()
            entry = {"t": time.time(), "line": line}
            self.loop.call_soon_threadsafe(self._log_add, entry)

    def _log_add(self, entry):
        self.log.append(entry)
        self.bus.publish("log", entry)

    # ---------- library
    def library_desc(self) -> dict:
        kind = self.settings.get("library_kind", "")
        if kind == "plex":
            return {"kind": "plex", "text": f"Plex: {self.settings.get('plex_name', 'server')} › "
                                            f"{self.settings.get('plex_section_title', 'Music')}"}
        if kind == "csv":
            return {"kind": "csv", "text": f"Plex export: {self.settings.get('library_name', 'library.csv')}"}
        if kind == "folder":
            return {"kind": "folder", "text": f"Music folder: {self.settings.get('library_path', '')}"}
        return {"kind": "", "text": "Not connected yet"}

    def plex(self) -> "C.PlexReadOnly":
        return C.PlexReadOnly(self.settings.get("plex_url", ""), self.settings.get("plex_token", ""))

    def read_details(self, progress) -> list:
        """Blocking. Your library album by album (see core.album_record)."""
        kind = self.settings.get("library_kind", "")
        if kind == "plex":
            details = self.plex().albums(self.settings.get("plex_section", ""), progress)
        else:
            path = self.settings.get("library_path", "")
            if kind not in ("csv", "folder") or not path or not os.path.exists(path):
                raise RuntimeError("Connect your library first (Settings → Your library).")
            details = C.load_library_details(path, progress)
        self.lib_cache.update({"key": _lib_key(self), "details": details, "t": time.time(),
                               "index": C.OwnedIndex(C.details_to_library(details)[0])})
        return details

    def read_library(self, progress) -> tuple[dict, dict | None]:
        """Blocking. Returns (library, plays or None)."""
        lib, plays = C.details_to_library(self.read_details(progress))
        return lib, (plays if self.settings.get("library_kind") == "plex" else None)

    # ---------- downloads
    def download_opts(self) -> dict:
        s = self.settings
        return {"folder": s.get("folder") or MUSIC_DIR, "quality": int(s.get("quality", 3)),
                "skip_history": bool(s.get("skip_history", True)), "source_subdirs": bool(s.get("source_subdirs", False)),
                "find_alternates": bool(s.get("find_alternates", True)),
                "main_artist_only": bool(s.get("main_artist_only", True))}

    def queue(self, items: list) -> int:
        if not self.backend.has_creds():
            raise web.HTTPBadRequest(text="Sign in to Tidal first (Settings).")
        o = self.download_opts()
        self.backend.apply_download_settings(o["folder"], o["quality"], o["skip_history"], o["source_subdirs"])
        added = 0
        for mtype, it in items:
            if mtype not in ("track", "album", "artist", "playlist") or not isinstance(it, dict) or "id" not in it:
                continue
            key = (mtype, str(it["id"]))
            if any((jv.job.media_type, jv.job.item_id) == key and jv.job.status in ("Queued", "Downloading…")
                   for jv in self.jobs.values()):
                continue
            if it.get("_label"):
                label = str(it.pop("_label"))[:200]
            elif mtype == "artist":
                label = f"{it.get('name', '')} — everything"
            else:
                artist = C.item_artist(it)
                label = f"{artist} — {it.get('title', '')}" if artist else it.get("title", "")
            self._job_n += 1
            job = C.DownloadJob(mtype, str(it["id"]), label, row=f"j{self._job_n}", data=it)
            self.jobs[job.row] = JobView(job)
            self.queued_keys.add(key)
            self.downloads.submit(job, o)
            self.bus.publish("job", self.jobs[job.row].to_dict())
            added += 1
        if added:
            self.save_queue()
        return added


# ======================================================================================
# HTTP handlers
# ======================================================================================
routes = web.RouteTableDef()


def S(request) -> State:
    return request.app["state"]


async def body(request) -> dict:
    try:
        return await request.json()
    except Exception:  # noqa: BLE001
        return {}


def ok(data=None, **kw):
    return web.json_response({"ok": True, **({"data": data} if data is not None else {}), **kw})


def suggestion_dict(s: C.Suggestion) -> dict:
    return {"album": s.album, "popularity": s.popularity, "because": sorted(s.because), "match": s.match,
            "disco": s.disco}


@routes.get("/")
async def index(request):
    return web.FileResponse(os.path.join(WEB_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@routes.get("/login")
async def login_page(request):
    return web.FileResponse(os.path.join(WEB_DIR, "login.html"))


@routes.post("/api/auth")
async def auth(request):
    b = await body(request)
    if not PASSWORD or not hmac.compare_digest(str(b.get("password", "")), PASSWORD):
        await asyncio.sleep(1.0)
        return web.json_response({"error": "Wrong password"}, status=401)
    resp = ok()
    resp.set_cookie("tr_auth", _auth_token(), max_age=180 * 86400, httponly=True, samesite="Strict")
    return resp


@routes.get("/api/state")
async def state(request):
    st = S(request)
    fp = st.backend.config.file.filepaths
    return web.json_response({
        "version": __version__, "logged_in": st.backend.has_creds(), "settings": {
            k: st.settings.get(k) for k in ("folder", "quality", "skip_history", "source_subdirs", "find_alternates",
                                            "use_plays", "plex_url", "plex_section_title", "plex_name", "library_kind",
                                            "library_path", "seeds", "similar", "inc_eps", "inc_own", "new_days",
                                            "new_singles", "gaps_top", "gaps_eps", "gaps_live", "gaps_comp",
                                            "search_source", "main_artist_only", "balance", "auto_discover")},
        "plex_token_set": bool(st.settings.get("plex_token")), "music_dir": MUSIC_DIR,
        "library": st.library_desc(),
        "naming": {"folder": fp.folder_format, "track": fp.track_format, "ascii": fp.restrict_characters,
                   "singles": fp.add_singles_to_folder, "disc": st.backend.config.file.downloads.disc_subdirectories,
                   "presets": [{"name": n, "folder": f, "track": t} for n, f, t in C.NAMING_PRESETS],
                   "folder_keys": C.FOLDER_KEYS, "track_keys": C.TRACK_KEYS},
        "qualities": [{"label": l, "value": v} for l, v in C.QUALITIES],
        "jobs": [jv.to_dict() for jv in st.jobs.values()],
        "current": st.downloads.current.row if st.downloads.current else None,
        "paused": st.downloads.paused,
        "log": list(st.log)[-200:],
        "suggest": {"running": st.suggest_running, "at": st.suggest.get("at", 0), "for_you": [], "new_hot": []},
        "gaps": {"running": st.gaps_running, "background": st.gaps_bg, "at": st.settings.get("gaps_at"),
                 "results": st.gaps_results,
                 "artists": [{"artist": a, "owned": len(t)} for a, t in st.gaps_lib.items()]},
        "queued": [list(k) for k in st.queued_keys],
    })


@routes.get("/api/events")
async def events(request):
    st = S(request)
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                       "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    q: asyncio.Queue = asyncio.Queue()
    st.bus.subs.add(q)
    try:
        await resp.write(b"retry: 3000\n\n")
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), 15)
                await resp.write(f"data: {json.dumps(ev)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        st.bus.subs.discard(q)
    return resp


# ---------- Tidal account
@routes.post("/api/login/start")
async def login_start(request):
    st = S(request)
    if st.login_task and not st.login_task.done():
        st.login_task.cancel()

    def on_link(link):
        st.bus.publish("login", {"stage": "link", "link": link})

    async def run():
        try:
            await st.backend.device_login(on_link)
            st.bus.publish("login", {"stage": "done"})
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            st.bus.publish("login", {"stage": "error", "error": C.friendly_error(e)})

    st.login_task = asyncio.ensure_future(run())
    return ok()


@routes.post("/api/logout")
async def logout(request):
    await S(request).backend.logout()
    return ok()


# ---------- browsing
def _api_error(e: Exception):
    return web.json_response({"error": C.friendly_error(e)}, status=502)


async def _tidal_or_none(coro, timeout=8.0):
    """Run a Tidal call, but give up quickly (None) if Tidal is rate-limiting or slow."""
    if C.tidal_cooling_down() > 0:
        coro.close()
        return None
    try:
        return await asyncio.wait_for(coro, timeout)
    except Exception:  # noqa: BLE001  (timeout, 429 after retries, network)
        return None


def _why_deezer() -> str:
    left = C.tidal_cooling_down()
    return (f"Tidal is rate-limiting right now (about {left:.0f}s left), so these results come from Deezer. "
            "Queue anything — it's matched to Tidal and downloads when Tidal is ready." if left else
            "Tidal didn't answer, so these results come from Deezer. Queue anything — it's matched to Tidal "
            "and downloads when Tidal is ready.")


@routes.get("/api/search")
async def search(request):
    st = S(request)
    q = request.query.get("q", "").strip()
    source = request.query.get("source", st.settings.get("search_source", "auto"))
    if not q:
        return web.json_response({"artists": [], "albums": [], "tracks": [], "source": "tidal"})
    if source != "deezer" and st.backend.has_creds():
        async def tidal():
            res = await asyncio.gather(st.backend.search("artist", q), st.backend.search("album", q),
                                       st.backend.search("track", q), return_exceptions=True)
            if all(isinstance(r, Exception) for r in res):
                raise res[0]
            return [r if not isinstance(r, Exception) else [] for r in res]
        res = await _tidal_or_none(tidal()) if source == "auto" else None
        if source == "tidal":
            try:
                res = await tidal()
            except Exception as e:  # noqa: BLE001
                return _api_error(e)
        if res is not None:
            a, al, t = res
            return web.json_response({"artists": a[:12], "albums": al[:30], "tracks": t[:30], "source": "tidal"})
    try:
        d = await st.deezer.search(q)
    except Exception as e:  # noqa: BLE001
        return _api_error(e)
    note = "" if source == "deezer" else (_why_deezer() if st.backend.has_creds() else
                                         "Showing Deezer results. Sign in to Tidal to download.")
    return web.json_response({**d, "source": "deezer", "note": note})


async def _tidal_page(st: "State", kind: str, i: str, fetch):
    """Serve a Tidal artist/album page: from cache, live, or - while Tidal is rate-limiting - a quick 429
    so the browser can show the same page from Deezer instead of waiting."""
    key = (kind, i)
    hit = st.page_cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        return web.json_response(hit[1])
    limited = {"error": f"Tidal is rate-limiting right now (about {C.tidal_cooling_down():.0f}s left).",
               "rate_limited": True}
    if C.tidal_cooling_down() > 0:
        return web.json_response(hit[1]) if hit else web.json_response(limited, status=429)
    try:
        data = await asyncio.wait_for(fetch(), 25)
    except Exception as e:  # noqa: BLE001
        if hit:
            return web.json_response(hit[1])
        if C.tidal_cooling_down() > 0 or isinstance(e, asyncio.TimeoutError):
            return web.json_response(limited, status=429)
        return _api_error(e)
    st.page_cache[key] = (time.time(), data)
    if len(st.page_cache) > 500:
        for k in sorted(st.page_cache, key=lambda k: st.page_cache[k][0])[:100]:
            st.page_cache.pop(k, None)
    return web.json_response(data)


@routes.get("/api/artist/{id}")
async def artist(request):
    st, i = S(request), request.match_info["id"]
    if i.startswith("dz:"):
        try:
            return web.json_response(await st.deezer.get_artist(i))
        except Exception as e:  # noqa: BLE001
            return _api_error(e)
    return await _tidal_page(st, "artist", i, lambda: st.backend.artist(i))


@routes.get("/api/artist/{id}/top")
async def artist_top(request):
    """An artist's most popular songs: Tidal, or Deezer while Tidal is busy / rate-limiting (cached for a day).
    Songs from albums already in your library are marked."""
    st, i = S(request), request.match_info["id"]
    name = request.query.get("n", "")
    key = ("top", i)
    hit = st.page_cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        items, source = hit[1], hit[2]
    else:
        items, source = [], "tidal"
        if not i.startswith("dz:") and C.tidal_cooling_down() <= 0 and st.backend.has_creds():
            try:
                r = await asyncio.wait_for(st.backend.api(f"artists/{i}/toptracks", {"limit": 20}), 12)
                items = [t for t in r.get("items", []) if t.get("title")]
            except Exception:  # noqa: BLE001
                items = []
        if not items:
            source = "deezer"
            try:
                dz = {"id": i} if i.startswith("dz:") else await C.Catalog(st.backend, st.deezer)._deezer_artist(name)
                if dz:
                    d = await st.deezer._get(f"/artist/{str(dz['id'])[3:]}/top", {"limit": 20})
                    items = [C.Deezer.track(t) for t in d.get("data", [])]
            except Exception as e:  # noqa: BLE001
                if not items:
                    return _api_error(e)
        seen, uniq = set(), []
        for t in items:  # the same song on several releases: keep its first (most popular) entry
            k = C.norm(t.get("title"))
            if k and k not in seen:
                seen.add(k)
                uniq.append(t)
        items = uniq[:10]
        if items:
            st.page_cache[key] = (time.time(), items, source)
    owned: list = []
    try:
        idx = await _library_index(st)
    except Exception:  # noqa: BLE001
        idx = None
    if idx is not None and items:
        albums = [{"id": str(t.get("id")), "title": (t.get("album") or {}).get("title", ""),
                   "artist": t.get("artist"), "artists": t.get("artists")} for t in items]
        owned = sorted(idx.owned_ids(name or C.item_artist(items[0]), albums))
    return web.json_response({"tracks": items, "source": source, "owned": owned})


@routes.get("/api/artist/{id}/similar")
async def artist_similar(request):
    """Similar artists for an artist page: Tidal, or Deezer while Tidal is rate-limiting (cached for a day)."""
    st, i = S(request), request.match_info["id"]
    name = request.query.get("n", "")
    key = ("similar", i)
    hit = st.page_cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        items = hit[1]
    else:
        cat = C.Catalog(st.backend, st.deezer, tidal_slots=8)  # someone is looking at this page: Tidal first
        try:
            raw = await asyncio.wait_for(cat.similar({"id": i, "name": name}), 30)
        except Exception as e:  # noqa: BLE001
            return _api_error(e)
        finally:
            await cat.close()
        items = [{"id": a.get("id"), "name": a.get("name"), "picture": a.get("picture")}
                 for a in raw if a.get("name") and C.norm(a.get("name")) != C.norm(name)][:18]
        if items:
            st.page_cache[key] = (time.time(), items)
    try:
        idx = await _library_index(st)
    except Exception:  # noqa: BLE001
        idx = None
    if idx is not None:
        items = [{**a, "in_library": C.norm(a["name"]) in idx.titles_of} for a in items]
    return web.json_response({"artists": items})


@routes.get("/api/album/{id}")
async def album(request):
    st, i = S(request), request.match_info["id"]
    if i.startswith("dz:"):
        try:
            return web.json_response(await st.deezer.get_album(i))
        except Exception as e:  # noqa: BLE001
            return _api_error(e)
    return await _tidal_page(st, "album", i, lambda: st.backend.album(i))


@routes.get("/api/netcheck")
async def netcheck(request):
    """Which public IP does TideRip's traffic leave from? Uses Mullvad's own checker."""
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get("https://am.i.mullvad.net/json") as r:
                d = await r.json(content_type=None)
        return web.json_response({"ip": d.get("ip"), "country": d.get("country"), "city": d.get("city"),
                                  "mullvad": bool(d.get("mullvad_exit_ip")),
                                  "server": d.get("mullvad_exit_ip_hostname")})
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"No internet from inside the container ({e.__class__.__name__}). "
                                           "If you use the VPN container, check that it's connected."}, status=502)


def _lib_key(st: "State"):
    s = st.settings
    return (s.get("library_kind"), s.get("library_path"), s.get("plex_url"), s.get("plex_section"))


_lib_lock = asyncio.Lock()


async def _library_index(st: "State"):
    """Your library as an OwnedIndex, read at most every 15 minutes (None if no library is connected)."""
    if not st.settings.get("library_kind"):
        return None
    async with _lib_lock:
        c = st.lib_cache
        if c.get("key") != _lib_key(st) or time.time() - c.get("t", 0) > 900 or "index" not in c:
            await asyncio.get_running_loop().run_in_executor(None, lambda: st.read_details(lambda *a: None))
        return c["index"]


async def _library_details(st: "State", fresh: bool = False) -> list:
    """Your library album by album, read at most every 15 minutes (or now, with fresh=True)."""
    if fresh and st.settings.get("library_kind"):
        async with _lib_lock:
            await asyncio.get_running_loop().run_in_executor(None, lambda: st.read_details(lambda *a: None))
    else:
        await _library_index(st)
    return st.lib_cache.get("details") or []


@routes.post("/api/owned")
async def owned(request):
    """Which of these releases by an artist are already in your library? (library cached for 15 minutes)"""
    st = S(request)
    b = await body(request)
    if not st.settings.get("library_kind"):
        return web.json_response({"available": False})
    try:
        index = await _library_index(st)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"Couldn't read your library: {e}"}, status=400)
    albums = [x for x in b.get("albums", []) if isinstance(x, dict)]
    ids = sorted(index.owned_ids(b.get("artist", ""), albums))
    return web.json_response({"available": True, "owned": ids, "any": bool(ids)})


@routes.get("/api/tidal-status")
async def tidal_status(request):
    return web.json_response({"cooldown": C.tidal_cooling_down()})


# ---------- downloads
@routes.post("/api/download")
async def download(request):
    b = await body(request)
    items = [(i[0], i[1]) for i in b.get("items", []) if isinstance(i, list) and len(i) == 2]
    n = S(request).queue(items)
    return ok(added=n)


@routes.post("/api/jobs/stop")
async def jobs_stop(request):
    st = S(request)
    if st.downloads.current is None:
        return web.json_response({"error": "Nothing is downloading."}, status=400)
    st.downloads.cancel_current()
    return ok()


@routes.post("/api/jobs/remove")
async def jobs_remove(request):
    st = S(request)
    b = await body(request)
    removed = []
    for jid in b.get("ids", []):
        jv = st.jobs.get(jid)
        if jv and jv.job.status == "Queued":
            jv.job.status = "Removed"
            st.queued_keys.discard((jv.job.media_type, jv.job.item_id))
            del st.jobs[jid]
            removed.append(jid)
    st.bus.publish("jobs_removed", removed)
    st.save_queue()
    return ok(removed=removed)


@routes.post("/api/jobs/clear")
async def jobs_clear(request):
    st = S(request)
    gone = [jid for jid, jv in st.jobs.items() if jv.job.status not in ("Queued", "Downloading…")]
    for jid in gone:
        del st.jobs[jid]
    st.bus.publish("jobs_removed", gone)
    st.save_queue()
    return ok(removed=gone)


# ---------- settings
@routes.post("/api/settings")
async def settings(request):
    st = S(request)
    b = await body(request)
    allowed = {"folder": str, "quality": int, "skip_history": bool, "source_subdirs": bool, "find_alternates": bool,
               "use_plays": bool, "seeds": int, "similar": int, "inc_eps": bool, "inc_own": bool, "new_days": int,
               "new_singles": bool, "gaps_top": int, "gaps_eps": bool, "gaps_live": bool, "gaps_comp": bool,
               "search_source": str, "main_artist_only": bool, "balance": int, "auto_discover": bool}
    for k, typ in allowed.items():
        if k in b:
            try:
                st.settings[k] = typ(b[k])
            except (TypeError, ValueError):
                return web.json_response({"error": f"Bad value for {k}"}, status=400)
    if "folder" in b:
        folder = os.path.abspath(st.settings["folder"])
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            return web.json_response({"error": f"Can't use that folder: {e}"}, status=400)
        st.settings["folder"] = folder
    st.backend.find_alternates = st.settings.get("find_alternates", True)
    st.save_settings()
    return ok()


@routes.post("/api/naming/preview")
async def naming_preview(request):
    b = await body(request)
    path, err = C.naming_preview(str(b.get("folder", "")), str(b.get("track", "")),
                                 S(request).settings.get("folder") or MUSIC_DIR)
    return web.json_response({"path": path.replace("\\", "/") if path else None, "error": err})


@routes.post("/api/naming")
async def naming_save(request):
    st = S(request)
    b = await body(request)
    folder, track = str(b.get("folder", "")).strip(), str(b.get("track", "")).strip()
    _, err = C.naming_preview(folder, track, "/music")
    if err:
        return web.json_response({"error": err}, status=400)
    for cfg in (st.backend.config.file, st.backend.config.session):
        cfg.filepaths.folder_format = folder
        cfg.filepaths.track_format = track
        cfg.filepaths.restrict_characters = bool(b.get("ascii"))
        cfg.filepaths.add_singles_to_folder = bool(b.get("singles"))
        cfg.downloads.disc_subdirectories = bool(b.get("disc"))
    st.backend.config.file.set_modified()
    st.backend.config.save_file()
    return ok()


# ---------- library: Plex (read-only), uploaded export, or folder
@routes.post("/api/plex/test")
async def plex_test(request):
    st = S(request)
    b = await body(request)
    token = b.get("token") or st.settings.get("plex_token", "")
    plex = C.PlexReadOnly(b.get("url", ""), token)
    try:
        name, secs = await asyncio.get_running_loop().run_in_executor(
            None, lambda: (plex.server_name(), plex.music_sections()))
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"name": name, "sections": secs, "url": plex.url})


@routes.post("/api/plex/save")
async def plex_save(request):
    st = S(request)
    b = await body(request)
    st.settings.update({"plex_url": C.PlexReadOnly(b.get("url", ""), "").url,
                        "plex_section": str(b.get("section", "")), "plex_section_title": b.get("section_title", "Music"),
                        "plex_name": b.get("name", "Plex"), "library_kind": "plex"})
    if b.get("token"):
        st.settings["plex_token"] = b["token"].strip()
    st.save_settings()
    st.gaps_lib = {}
    st.lib_cache.clear()
    return ok(library=st.library_desc())


@routes.post("/api/library/upload")
async def library_upload(request):
    st = S(request)
    data = await request.read()
    if not data or len(data) > 300 * 1024 * 1024:
        return web.json_response({"error": "Empty or too large."}, status=400)
    path = os.path.join(C.APP_DIR, "library_export.csv")
    os.makedirs(C.APP_DIR, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    try:
        lib = await asyncio.get_running_loop().run_in_executor(None, lambda: C.load_library_csv(path, lambda *a: None))
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=400)
    st.settings.update({"library_kind": "csv", "library_path": path,
                        "library_name": request.headers.get("X-Filename", "library.csv")[:120]})
    st.save_settings()
    st.gaps_lib = {}
    st.lib_cache.clear()
    return ok(library=st.library_desc(), artists=len(lib), albums=sum(len(v) for v in lib.values()))


@routes.post("/api/library/folder")
async def library_folder(request):
    st = S(request)
    b = await body(request)
    path = os.path.abspath(str(b.get("path", "")))
    if not os.path.isdir(path):
        return web.json_response({"error": f"{path} isn't a folder inside the container. Map it in the "
                                           "Docker settings first."}, status=400)
    st.settings.update({"library_kind": "folder", "library_path": path})
    st.save_settings()
    st.gaps_lib = {}
    st.lib_cache.clear()
    return ok(library=st.library_desc())


# ---------- suggestions
async def _fresh_suggestions(st: "State") -> dict:
    """Saved suggestions minus anything that is in your library now (re-checked every time they're shown)."""
    data = st.suggest
    try:
        index = await _library_index(st)
    except Exception:  # noqa: BLE001
        index = None
    loop = asyncio.get_running_loop()
    fy, nh = await asyncio.gather(loop.run_in_executor(None, C.drop_owned, index, list(data.get("for_you", []))),
                                  loop.run_in_executor(None, C.drop_owned, index, list(data.get("new_hot", []))))
    return {"running": st.suggest_running, "at": data.get("at", 0), "for_you": fy, "new_hot": nh}


@routes.get("/api/suggest")
async def suggest_get(request):
    st = S(request)
    items = st.suggest.get("for_you", []) + st.suggest.get("new_hot", [])
    if items and not st.suggest_running and not st.genre_running and any("genre" not in x for x in items):
        async def fill():  # suggestions saved by an older version: add genres in the background
            st.genre_running = True
            try:
                await C.add_genres(st.deezer, items)
                st._save_json("suggestions.json", st.suggest)
                st.bus.publish("suggest_done", {**await _fresh_suggestions(st), "quiet": True})
            except Exception as e:  # noqa: BLE001
                log.warning("Couldn't look up genres: %s", e)
            finally:
                st.genre_running = False
        asyncio.ensure_future(fill())
    return web.json_response(await _fresh_suggestions(st))


async def _run_suggest(st: "State", background: bool = False):
    """Find suggestions (For you + New & Hot). In the background it is quiet and gentler on Tidal."""
    s = st.settings
    loop = asyncio.get_running_loop()

    def progress(text, pct):
        st.bus.publish("suggest_progress", {"text": text, "pct": pct, "background": background})

    st.suggest_running = True
    try:
        library, plays = await loop.run_in_executor(None, lambda: st.read_library(progress))
        if not library:
            raise RuntimeError("No artists/albums found in your library.")
        top = []
        if s.get("use_plays", True) and s.get("library_kind") == "plex":
            try:
                top = await loop.run_in_executor(None, lambda: st.plex().top_tracks(s.get("plex_section", "")))
            except Exception as e:  # noqa: BLE001
                log.warning("Couldn't read most-played songs from Plex: %s", e)
        if not s.get("use_plays", True):
            plays = None
        progress(f"Your library: {len(library)} artists, {sum(len(v) for v in library.values())} albums. "
                 "Looking for music…", 0)
        out, hot = await st.backend.suggest(library, int(s.get("seeds", 30)), int(s.get("similar", 60)),
                                            bool(s.get("inc_eps", False)), bool(s.get("inc_own", False)),
                                            progress, int(s.get("new_days", 90)), bool(s.get("new_singles", True)),
                                            plays, top, int(s.get("balance", 50)) / 100,
                                            tidal_slots=1 if background else 2)
        fresh = {"for_you": [suggestion_dict(x) for x in out], "new_hot": [suggestion_dict(x) for x in hot],
                 "at": time.time()}
        progress("Sorting suggestions by genre…", 100)
        try:
            await C.add_genres(st.deezer, fresh["for_you"] + fresh["new_hot"], progress)
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't look up genres: %s", e)
        st.suggest = fresh
        st._save_json("suggestions.json", st.suggest)
        st.suggest_running = False
        st.bus.publish("suggest_done", {**await _fresh_suggestions(st), "quiet": background})
    except Exception as e:  # noqa: BLE001
        if background:
            log.warning("Background suggestions refresh failed: %s", e)
            st.bus.publish("suggest_done", {**await _fresh_suggestions(st), "quiet": True})
        else:
            st.bus.publish("suggest_failed", {"error": C.friendly_error(e) if not isinstance(e, RuntimeError) else str(e)})
    finally:
        st.suggest_running = False


@routes.post("/api/suggest")
async def suggest(request):
    st = S(request)
    if st.suggest_running:
        return web.json_response({"error": "Already running."}, status=409)
    if not st.backend.has_creds():
        return web.json_response({"error": "Sign in to Tidal first (Settings)."}, status=400)
    asyncio.ensure_future(_run_suggest(st))
    return ok()


# ---------- fill the gaps
async def _gaps_library(st: "State", progress=None) -> list:
    async with _lib_lock:
        details = await asyncio.get_running_loop().run_in_executor(
            None, lambda: st.read_details(progress or (lambda *a: None)))
    lib, _ = C.details_to_library(details)
    skip = {C.norm("Various Artists"), C.norm("Various"), C.norm("Unknown Artist"), ""}
    st.gaps_lib = {a: t for a, t in lib.items() if C.norm(a) not in skip}
    st.gaps_details = collections.defaultdict(list)
    for r in details:
        st.gaps_details[r["artist"]].append(r)
    return details


def _gaps_artists_list(st: "State") -> list:
    return sorted(({"artist": a, "owned": len(t)} for a, t in st.gaps_lib.items()),
                  key=lambda x: (-x["owned"], x["artist"].casefold()))


@routes.post("/api/gaps/load")
async def gaps_load(request):
    st = S(request)
    try:
        await _gaps_library(st, lambda t, p: st.bus.publish("gaps_progress", {"text": t, "pct": p}))
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"artists": _gaps_artists_list(st)})


def _gap_opts(st: "State", b: dict | None = None) -> dict:
    s, b = st.settings, b or {}
    return {"eps": bool(b.get("eps", s.get("gaps_eps", False))), "hide_live": bool(b.get("hide_live", s.get("gaps_live", True))),
            "hide_comp": bool(b.get("hide_comp", s.get("gaps_comp", True)))}


async def _run_gaps(st: "State", artists: list, opts: dict, background: bool = False, fresh: bool = False):
    st.gaps_cancel = asyncio.Event()
    st.gaps_running, st.gaps_bg = True, background
    last_save = [time.time()]

    def on_result(res):
        res = {**res, "owned_titles": None}
        st.gaps_results[res["artist"]] = res
        st.bus.publish("gap", res)
        if time.time() - last_save[0] > 20:
            last_save[0] = time.time()
            st._save_json("gaps_results.json", st.gaps_results)

    def progress(text, pct):
        st.bus.publish("gaps_progress", {"text": text, "pct": pct, "background": background})

    st.bus.publish("gaps_started", {"count": len(artists), "background": background})
    try:
        await C.scan_gaps(st.backend, st.gaps_lib, artists, opts, on_result, progress, st.gaps_cancel,
                          st.gaps_details, tidal_slots=1 if background else 2, fresh=fresh)
        if not st.gaps_cancel.is_set() and len(artists) >= len(st.gaps_lib):
            st.settings["gaps_at"] = time.time()
            st.save_settings()
    except Exception as e:  # noqa: BLE001
        progress(f"✗ {C.friendly_error(e)}", 100)
    finally:
        st.gaps_running, st.gaps_bg = False, False
        st._save_json("gaps_results.json", st.gaps_results)
        st.bus.publish("gaps_done", {"background": background, "at": st.settings.get("gaps_at")})


@routes.post("/api/gaps/scan")
async def gaps_scan(request):
    st = S(request)
    if st.gaps_running and st.gaps_bg:  # a background refresh is running: take over (its work is cached)
        st.gaps_cancel.set()
        for _ in range(100):
            if not st.gaps_running:
                break
            await asyncio.sleep(0.1)
    if st.gaps_running:
        return web.json_response({"error": "Already checking."}, status=409)
    if not st.gaps_lib:
        try:
            await _gaps_library(st)
        except Exception as e:  # noqa: BLE001
            return web.json_response({"error": str(e)}, status=400)
    b = await body(request)
    artists = [a for a in b.get("artists", []) if a in st.gaps_lib]
    if not artists:
        n = int(b.get("top", 0) or 0)
        ranked = [x["artist"] for x in _gaps_artists_list(st)]
        artists = ranked[:n] if n > 0 else ranked
    asyncio.ensure_future(_run_gaps(st, artists, _gap_opts(st, b), fresh=bool(b.get("fresh"))))
    return ok(count=len(artists))


async def discovery_loop(st: "State"):
    """Keeps Fill the gaps and For you ready: re-checks your artists once a day and refreshes suggestions every
    few days, in the background, mostly from Deezer so Tidal stays free for downloads."""
    await asyncio.sleep(int(os.environ.get("TIDERIP_DISCOVER_DELAY", "120")))
    while True:
        s = st.settings
        try:
            if s.get("auto_discover", True) and s.get("library_kind"):
                if not st.gaps_running and time.time() - float(s.get("gaps_at") or 0) > 20 * 3600:
                    await _gaps_library(st)
                    if st.gaps_lib:
                        log.info("Background: checking %d artists for missing albums", len(st.gaps_lib))
                        await _run_gaps(st, [x["artist"] for x in _gaps_artists_list(st)], _gap_opts(st),
                                        background=True)
                if (st.backend.has_creds() and not st.suggest_running
                        and time.time() - float(st.suggest.get("at") or 0) > 3 * 86400):
                    log.info("Background: refreshing suggestions")
                    await _run_suggest(st, background=True)
        except Exception as e:  # noqa: BLE001
            log.warning("Background discovery: %s", e)
        await asyncio.sleep(1800)


@routes.post("/api/gaps/stop")
async def gaps_stop(request):
    S(request).gaps_cancel.set()
    return ok()


# ---------- pause / resume the whole queue (remembered across restarts)
@routes.post("/api/queue/pause")
async def queue_pause(request):
    st = S(request)
    b = await body(request)
    paused = bool(b.get("paused", True))
    st.settings["queue_paused"] = paused
    st.save_settings()
    if paused:
        await asyncio.get_running_loop().run_in_executor(None, st.downloads.pause)
    else:
        st.downloads.resume()
    st.bus.publish("paused", paused)
    return ok(paused=paused)


# ---------- complete an album you only partly have
def _find_record(details: list, artist: str, title: str, key=None):
    if key:
        for r in details:
            if r.get("key") and str(r["key"]) == str(key):
                return r
    na, nt = C.norm(artist), C.norm(title)
    return next((r for r in details if C.norm(r["artist"]) == na and C.norm(r["title"]) == nt), None) or \
        next((r for r in details if C.norm(r["title"]) == nt and (na in C.norm(r["artist"]) or C.norm(r["artist"]) in na)),
             None)


def _songs_you_have(st: "State", rec: dict) -> tuple[list, str | None]:
    """Blocking. (titles of the songs you have of this album, its folder inside this container or None)."""
    roots = [st.settings.get("folder") or MUSIC_DIR, MUSIC_DIR]
    if st.settings.get("library_kind") == "folder":
        roots.append(st.settings.get("library_path", ""))
    songs, path = list(rec.get("songs") or []), rec.get("path")
    if st.settings.get("library_kind") == "plex" and rec.get("key"):
        try:
            tracks = st.plex().album_tracks(rec["key"])
            songs = [t["title"] for t in tracks if t["title"]] or songs
            files = [t["file"] for t in tracks if t.get("file")]
            if files:
                path = os.path.dirname(files[0])
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't read the album's songs from Plex: %s", e)
    into = C.map_library_path(path, roots)
    if into and not os.path.normpath(into).startswith(tuple(os.path.normpath(r) for r in roots if r)):
        into = None  # only ever write inside your music folder
    if into:
        on_disk = C.read_song_titles(into)
        if on_disk:
            songs = on_disk
    return songs, into


@routes.post("/api/complete")
async def complete(request):
    """Queue the songs you're missing from an album you only partly have."""
    st = S(request)
    b = await body(request)
    album = b.get("album")
    if not isinstance(album, dict) or "id" not in album:
        return web.json_response({"error": "Which album?"}, status=400)
    details = await _library_details(st)
    rec = _find_record(details, str(b.get("artist", "")), str(b.get("title", "")), b.get("key"))
    if rec is None:
        return web.json_response({"error": "Couldn't find that album in your library any more."}, status=404)
    songs, into = await asyncio.get_running_loop().run_in_executor(None, _songs_you_have, st, rec)
    item = {k: v for k, v in album.items() if not k.startswith("_")}
    item.update({"have": songs[:600], "into": into,
                 "_label": f"{C.item_artist(album) or rec['artist']} — {album.get('title', '')} (missing songs)"})
    n = st.queue([("album", item)])
    return ok(added=n, have=len(songs), into=into)


# ---------- duplicates (read-only report)
@routes.get("/api/duplicates")
async def duplicates(request):
    st = S(request)
    if not st.settings.get("library_kind"):
        return web.json_response({"error": "Connect your library first (Settings → Your library)."}, status=400)
    try:
        details = await _library_details(st, fresh=request.query.get("fresh") == "1")
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"Couldn't read your library: {e}"}, status=400)
    loop = asyncio.get_running_loop()
    groups = await loop.run_in_executor(None, C.find_duplicates, details)
    if st.settings.get("library_kind") == "plex":
        plex = st.plex()
        machine = st.lib_cache.get("machine")
        if not machine:
            try:
                machine = st.lib_cache["machine"] = await loop.run_in_executor(None, plex.machine_id)
            except Exception:  # noqa: BLE001
                machine = None
        for g in groups:
            for c in g["copies"]:
                if machine and c.get("key"):
                    c["link"] = plex.web_link(machine, c["key"])
    extra = sum(len(g["copies"]) - 1 for g in groups)
    return web.json_response({"groups": groups, "albums": len(details), "extra": extra,
                              "kind": st.settings.get("library_kind")})


# ---------- health
def _check(id_, name, state, text, hint=""):
    return {"id": id_, "name": name, "state": state, "text": text, "hint": hint}


async def _health_tidal(st: "State", deep: bool) -> list:
    out = []
    if not st.backend.has_creds():
        return [_check("tidal", "Tidal account", "bad", "Not signed in.", "Settings → Log in to Tidal.")]
    t = st.backend.config.file.tidal
    country = getattr(t, "country_code", "") or ""
    cool = C.tidal_cooling_down()
    if cool:
        out.append(_check("ratelimit", "Tidal rate limit", "warn",
                          f"Tidal asked TideRip to slow down — pausing Tidal requests for {int(cool)}s more.",
                          "Searching and suggestions use Deezer meanwhile; downloads wait and then carry on."))
    else:
        out.append(_check("ratelimit", "Tidal rate limit", "ok", "Not rate-limited."))
    if not deep or cool:
        out.insert(0, _check("tidal", "Tidal account", "ok", f"Signed in{f' ({country})' if country else ''}.",
                             "Not tested live right now (rate-limited)." if cool else ""))
        return out
    try:
        await asyncio.wait_for(st.backend.ensure_client(), 15)
        await asyncio.wait_for(st.backend.search("artist", "Adele"), 15)
        st.backend.persist_tokens()
        out.insert(0, _check("tidal", "Tidal account", "ok",
                             f"Signed in and working{f' — account country {country}' if country else ''}."))
    except Exception as e:  # noqa: BLE001
        out.insert(0, _check("tidal", "Tidal account", "bad", C.friendly_error(e),
                             "If this keeps happening, sign out and back in (Settings)."))
    return out


async def _health_net() -> list:
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get("https://am.i.mullvad.net/json") as r:
                d = await r.json(content_type=None)
    except Exception as e:  # noqa: BLE001
        return [_check("vpn", "Internet / VPN", "bad", f"No internet from inside the container ({e.__class__.__name__}).",
                       "If TideRip runs through the VPN container, check that the VPN is connected.")]
    where = ", ".join(x for x in (d.get("city"), d.get("country")) if x)
    if d.get("mullvad_exit_ip"):
        return [_check("vpn", "Internet / VPN", "ok",
                       f"Online through Mullvad ({d.get('mullvad_exit_ip_hostname') or where}) — {d.get('ip')}.")]
    return [_check("vpn", "Internet / VPN", "warn", f"Online, but not through Mullvad — Tidal sees {d.get('ip')} ({where}).",
                   "Fine if you don't use a VPN. Otherwise run TideRip through the gluetun container (see the guide).")]


async def _health_deezer(st: "State") -> list:
    try:
        await asyncio.wait_for(st.deezer._get("/genre"), 12)
        return [_check("deezer", "Deezer (backup catalogue)", "ok", "Reachable — used while Tidal is rate-limiting.")]
    except Exception as e:  # noqa: BLE001
        return [_check("deezer", "Deezer (backup catalogue)", "warn", f"Not reachable ({e}).",
                       "Only matters while Tidal is rate-limiting.")]


async def _health_library(st: "State") -> list:
    kind = st.settings.get("library_kind", "")
    if not kind:
        return [_check("library", "Your library", "off", "Not connected.",
                       "Settings → Your library (Plex, an export file or a music folder).")]
    loop = asyncio.get_running_loop()
    try:
        if kind == "plex":
            name = await loop.run_in_executor(None, st.plex().server_name)
            where = f"Plex server “{name}”, read-only"
        else:
            path = st.settings.get("library_path", "")
            if not os.path.exists(path):
                return [_check("library", "Your library", "bad", f"{path} is missing.", "Connect it again in Settings.")]
            where = "Plex export file" if kind == "csv" else f"music folder {path}"
        details = await asyncio.wait_for(_library_details(st), 120)
        songs = sum(int(r.get("tracks") or 0) for r in details)
        return [_check("library", "Your library", "ok" if details else "warn",
                       f"{where}: {len(details):,} albums{f', {songs:,} songs' if songs else ''}.",
                       "" if details else "No albums found — check the library section / file.")]
    except Exception as e:  # noqa: BLE001
        return [_check("library", "Your library", "bad", str(e))]


def _health_disk(st: "State") -> list:
    import shutil
    import tempfile
    out = []
    for id_, name, path, low in (("music", "Music folder", st.settings.get("folder") or MUSIC_DIR, 20),
                                 ("config", "Config folder", C.APP_DIR, 1)):
        try:
            u = shutil.disk_usage(path)
            free = u.free / 1e9
            with tempfile.NamedTemporaryFile(dir=path, prefix=".tiderip-check-"):
                pass
            state = "bad" if free < low / 10 else "warn" if free < low else "ok"
            out.append(_check(id_, name, state, f"{path} — writable, {free:,.1f} GB free of {u.total / 1e9:,.0f} GB.",
                              "Running low on space." if state != "ok" else ""))
        except FileNotFoundError:
            out.append(_check(id_, name, "bad", f"{path} doesn't exist inside the container.",
                              "Check the volume mapping in Unraid's Docker settings."))
        except PermissionError:
            out.append(_check(id_, name, "bad", f"{path} isn't writable.",
                              "Check the folder's permissions (TideRip runs as nobody:users, 99:100)."))
        except OSError as e:
            out.append(_check(id_, name, "bad", f"{path}: {e}"))
    if shutil.which("ffmpeg"):
        out.append(_check("ffmpeg", "ffmpeg", "ok", "Installed."))
    else:
        out.append(_check("ffmpeg", "ffmpeg", "warn", "Not found.", "Only needed for converting audio."))
    return out


def _health_queue(st: "State") -> list:
    jobs = list(st.jobs.values())
    waiting = sum(1 for j in jobs if j.job.status == "Queued")
    failed = [j for j in jobs if j.job.status.startswith(("Failed", "Done with"))]
    cur = st.downloads.current
    bits = [f"downloading “{cur.label}”" if cur else "nothing downloading", f"{waiting} waiting"]
    if st.downloads.paused:
        return [_check("queue", "Download queue", "warn", "Paused — " + ", ".join(bits) + ".", "Press ▶ Resume to carry on.")]
    if failed:
        return [_check("queue", "Download queue", "warn", ", ".join(bits).capitalize() +
                       f"; {len(failed)} item(s) had errors.", "Open Downloads to see which songs failed.")]
    return [_check("queue", "Download queue", "ok", ", ".join(bits).capitalize() + ".")]


@routes.get("/api/health")
async def health(request):
    st = S(request)
    deep = request.query.get("deep", "1") != "0"
    parts = await asyncio.gather(_health_tidal(st, deep), _health_net(), _health_deezer(st), _health_library(st),
                                 return_exceptions=True)
    checks = []
    for p in parts:
        checks += p if isinstance(p, list) else [_check("x", "Check", "bad", str(p))]
    checks += await asyncio.get_running_loop().run_in_executor(None, _health_disk, st)
    checks += _health_queue(st)
    errors = [e for e in list(st.log)[::-1] if "[ERROR]" in e["line"] or "[WARNING]" in e["line"]][:12]
    return web.json_response({"checks": checks, "errors": errors, "version": __version__, "at": time.time(),
                              "worst": max((("off", "ok", "warn", "bad").index(c["state"]) for c in checks), default=1)})


@routes.get("/api/version")
async def version(request):
    return web.json_response({"version": __version__})


# ======================================================================================
# Startup
# ======================================================================================
async def on_startup(app):
    st: State = app["state"]
    st.loop = asyncio.get_running_loop()
    st.bus.loop = st.loop
    st.restore_queue()
    app["flush"] = asyncio.ensure_future(st.flush_loop())
    app["discover"] = asyncio.ensure_future(discovery_loop(st))
    threading.Thread(target=st.log_pump, daemon=True).start()
    lg = logging.getLogger("streamrip")
    h = C._UiLogHandler()
    h.setFormatter(logging.Formatter("%(message)s"))
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    if st.backend.has_creds():
        async def warm():
            try:
                await st.backend.ensure_client()
            except Exception as e:  # noqa: BLE001
                log.warning("Tidal sign-in check failed: %s", e)
        asyncio.ensure_future(warm())


async def on_shutdown(app):
    st: State = app["state"]
    st.downloads.stopping = True
    st.save_queue()  # before stopping the download, so it is saved as "still to do"
    C.CATALOG_CACHE.save(True)
    st.downloads.shutdown()
    log.info("Saved the download queue; it resumes on the next start.")


async def on_cleanup(app):
    app["state"].downloads.shutdown()
    await app["state"].deezer.close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=300 * 1024 * 1024)
    app["state"] = State(Bus())
    app.add_routes(routes)
    app.router.add_static("/static/", WEB_DIR, show_index=False)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    log.info("TideRip %s on port %d - local network only (%s)", __version__, PORT,
             ", ".join(str(n) for n in ALLOWED_NETS))
    web.run_app(make_app(), host=os.environ.get("TIDERIP_HOST", "0.0.0.0"), port=PORT, print=None)


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main()
