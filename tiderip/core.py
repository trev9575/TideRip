"""
TideRip core: Tidal search/browse, the isolated download engine, suggestions, Fill the gaps,
read-only Plex access and file naming - shared by the web server. Built on streamrip
(https://github.com/nathom/streamrip, GPL-3.0).
"""

from __future__ import annotations

import io
import os
import sys

# --------------------------------------------------------------------------------------
# Log lines (from the download processes and the streamrip logger) are queued here for the UI.
# --------------------------------------------------------------------------------------
import queue
import threading

_LOG_QUEUE: "queue.Queue[str]" = queue.Queue()




import asyncio
import json
import math
import random
import logging
import re
import time
import traceback
import webbrowser
from collections import Counter, defaultdict
from dataclasses import dataclass, field


import aiohttp
import mutagen


import streamrip.progress as sr_progress
from streamrip.config import (
    DEFAULT_CONFIG_PATH,
    Config,
    OutdatedConfigError,
    set_user_defaults,
)
from streamrip.client import TidalClient
from streamrip.exceptions import NonStreamableError
from streamrip.rip.main import Main  # also sets the Windows selector loop policy
import streamrip.client.tidal as sr_tidal

# --------------------------------------------------------------------------------------
# Network resilience. A long-running GUI keeps HTTP connections around far longer than the
# one-shot `rip` CLI does; Tidal silently drops idle ones, and the next request on that socket
# fails with "[WinError 10054] connection forcibly closed". Retry those (and 429/5xx) here.
# --------------------------------------------------------------------------------------
_TRANSIENT = (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError,
              ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def is_transient(e: BaseException) -> bool:
    if isinstance(e, _TRANSIENT):
        return True
    if isinstance(e, OSError) and getattr(e, "winerror", None) in (10053, 10054, 10060):
        return True
    if isinstance(e, aiohttp.ClientResponseError) and e.status in (429, 500, 502, 503, 504):
        return True
    return False


_orig_api_request = sr_tidal.TidalClient._api_request


# ---- Tidal rate limiting (HTTP 429) ------------------------------------------------------
# One shared "cool-down until" time, stored in a small file so the window AND every download
# process obey it together. When Tidal says 429, *everyone* pauses (instead of each track
# hammering it again on its own timer), and the client that got the 429 slows its request rate.
_COOLDOWN_PATH = os.path.join(os.path.dirname(DEFAULT_CONFIG_PATH), ".tidal_cooldown")


def _cooldown_until() -> float:
    try:
        with open(_COOLDOWN_PATH) as f:
            return float(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def _set_cooldown(until: float) -> bool:
    """Extend the shared cool-down. Returns True if this call started a new pause (so log it once)."""
    cur = _cooldown_until()
    if until <= cur:
        return False
    try:
        with open(_COOLDOWN_PATH, "w") as f:
            f.write(f"{until:.3f}")
    except OSError:
        pass
    return cur < time.time()


async def _wait_for_cooldown():
    while True:
        left = _cooldown_until() - time.time()
        if left <= 0:
            return
        await asyncio.sleep(left + random.uniform(0.2, 2.0))  # jitter: don't all resume at once


def _retry_after(e) -> float | None:
    try:
        v = (getattr(e, "headers", None) or {}).get("Retry-After")
        return float(v) if v else None
    except (TypeError, ValueError):
        return None


_RECENT_429: list = []  # times of recent 429 pauses in this process (for escalation)


def _speed_back_up(client):
    """After a run of successful requests, raise the rate again (towards streamrip's 60/min)."""
    try:
        client._ok_streak = getattr(client, "_ok_streak", 0) + 1
        if client._ok_streak < 30:
            return
        client._ok_streak = 0
        import aiolimiter
        cur = getattr(getattr(client, "rate_limiter", None), "max_rate", 60) or 60
        if cur < 60:
            client.rate_limiter = aiolimiter.AsyncLimiter(min(60, int(cur * 1.25) + 1), 60)
    except Exception:  # noqa: BLE001
        pass


def _slow_down(client):
    """Cut this client's request rate after a 429 (streamrip's default is 60/min)."""
    try:
        import aiolimiter
        lim = getattr(client, "rate_limiter", None)
        cur = getattr(lim, "max_rate", 60) or 60
        new = max(10, int(cur * 0.6))
        if new < cur:
            client.rate_limiter = aiolimiter.AsyncLimiter(new, 60)
            return new
    except Exception:  # noqa: BLE001
        pass
    return None


async def _api_request_with_retry(self, path, params=None, base=sr_tidal.BASE):
    log = logging.getLogger("streamrip")
    net_tries = 0
    limit_hits = 0
    notfound_retried = False
    while True:
        await _wait_for_cooldown()
        try:
            res = await _orig_api_request(self, path, dict(params) if params else None, base)
            _speed_back_up(self)
            return res
        except NonStreamableError:
            # Tidal answers 404 for region-locked tracks, but very occasionally a 404 is a blip.
            if not notfound_retried and path.startswith("tracks/"):
                notfound_retried = True
                await asyncio.sleep(1.5)
                continue
            raise
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status", None) == 429:
                limit_hits += 1
                if limit_hits > 8:  # ~10 minutes of being refused: give up on this request
                    raise
                self._ok_streak = 0
                now = time.time()
                _RECENT_429[:] = [t for t in _RECENT_429 if now - t < 150]
                escalate = max(limit_hits - 1, len(_RECENT_429))
                wait = _retry_after(e) or min(120.0, 10.0 * 2 ** escalate)
                if _set_cooldown(now + wait):
                    _RECENT_429.append(now)
                    rate = _slow_down(self)
                    log.info("Tidal says too many requests (HTTP 429). Pausing all Tidal requests for %.0fs"
                             "%s — downloads continue automatically.", wait,
                             f" and slowing down to {rate} requests/min" if rate else "")
                continue
            if not is_transient(e):
                raise
            net_tries += 1
            if net_tries > 4:
                raise
            wait = 0.5 * 2 ** (net_tries - 1) + random.uniform(0, 0.5)
            log.info("Connection to Tidal dropped (%s); retrying in %.1fs (%d/4)…",
                     e.__class__.__name__, wait, net_tries)
            await asyncio.sleep(wait)


sr_tidal.TidalClient._api_request = _api_request_with_retry

import streamrip.client.client as sr_client  # noqa: E402

_orig_get_session = sr_client.Client.get_session


async def _hardened_get_session(headers=None, verify_ssl=True):
    """No 5-minute cap per request (big hi-res files on slow links), but fail fast on dead sockets,
    and don't keep idle connections around long enough for Tidal to drop them."""
    sess = await _orig_get_session(headers, verify_ssl)
    try:
        sess._timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90)
    except Exception:  # noqa: BLE001
        pass
    try:
        sess.connector._keepalive_timeout = 8.0
    except Exception:  # noqa: BLE001
        pass
    return sess


sr_client.Client.get_session = staticmethod(_hardened_get_session)

APP_NAME = "TideRip"
APP_DIR = os.path.dirname(DEFAULT_CONFIG_PATH)
SETTINGS_PATH = os.path.join(APP_DIR, "tiderip.json")

QUALITIES = [
    ("Hi-Res FLAC (24-bit, best)", 3),
    ("CD-quality FLAC (16-bit)", 2),
    ("High AAC (320 kbps, smaller files)", 1),
    ("Normal AAC (256 kbps, smallest)", 0),
]
AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".alac", ".aac", ".ogg", ".opus", ".wav",
              ".aiff", ".aif", ".wma", ".ape", ".wv", ".dsf"}

logger = logging.getLogger("streamrip")


# ======================================================================================
# Helpers
# ======================================================================================
def tidal_image_url(image_id: str | None, size: int = 320) -> str | None:
    if not image_id:
        return None
    return f"https://resources.tidal.com/images/{image_id.replace('-', '/')}/{size}x{size}.jpg"


def fmt_duration(seconds) -> str:
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return ""
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def year_of(item: dict) -> str:
    d = item.get("releaseDate") or item.get("streamStartDate") or ""
    return d[:4]


_PAREN_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_NONWORD_RE = re.compile(r"[^\w]+", re.UNICODE)


def norm(s: str | None) -> str:
    """Normalise a title/artist for loose matching (drops '(Deluxe)', punctuation...)."""
    if not s:
        return ""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))  # "JAŸ-Z" -> "JAY-Z", "Sangaré" -> "Sangare"
    s = s.casefold()
    s = _PAREN_RE.sub(" ", s)
    s = re.sub(r"\s[-–:]\s.*\b(remaster(ed)?|deluxe|edition|version|anniversary|expanded|bonus|mono|stereo)\b.*$",
               " ", s)
    s = re.sub(r"\b(deluxe|expanded|remastered|special|anniversary)( edition)?$", " ", s.strip())
    s = s.replace("&", " and ")
    s = re.sub(r"\b(the|a)\b", " ", s)
    s = _NONWORD_RE.sub("", s)
    return s


def item_artist(item: dict) -> str:
    if item.get("artist") and isinstance(item["artist"], dict):
        return item["artist"].get("name", "")
    arts = item.get("artists") or []
    return ", ".join(a.get("name", "") for a in arts)


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(d: dict):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass


# ======================================================================================
# Async runner: one asyncio loop in a background thread; the GUI submits coroutines.
# ======================================================================================
class AsyncRunner:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro, on_done=None, on_error=None, ui=None):
        """Run coro on the loop; call on_done(result)/on_error(exc) on the Tk thread."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def _cb(f):
            try:
                res = f.result()
            except Exception as e:  # noqa: BLE001
                if on_error and ui:
                    ui.call(on_error, e)
                else:
                    logger.error("Background task failed: %s", e)
                return
            if on_done and ui:
                ui.call(on_done, res)

        fut.add_done_callback(_cb)
        return fut


# ======================================================================================
# Progress manager that streamrip writes into (replaces its rich progress bars)
# ======================================================================================
class GuiProgressManager:
    """Drop-in replacement for streamrip.progress.ProgressManager."""

    def __init__(self, ui: "UiBridge"):
        self.ui = ui
        self._next = 0
        self.titles: list[str] = []

    def get_callback(self, total: int, desc: str):
        self._next += 1
        tid = self._next
        title = self.titles[-1] if self.titles else ""
        state = {"done": 0, "total": max(int(total or 0), 1), "t0": time.time(), "last": 0.0}
        self.ui.post("prog_start", tid, f"{title} — {desc}" if title else desc, state["total"])

        def _update(x: int):
            state["done"] += x
            now = time.time()
            if now - state["last"] > 0.15 or state["done"] >= state["total"]:
                state["last"] = now
                el = max(now - state["t0"], 1e-3)
                self.ui.post("prog_update", tid, state["done"], state["total"], state["done"] / el)

        def _done():
            self.ui.post("prog_done", tid)

        return sr_progress.Handle(_update, _done)

    def add_title(self, title: str):
        self.titles.append(title.strip())
        self.ui.post("titles", list(self.titles))

    def remove_title(self, title: str):
        try:
            self.titles.remove(title.strip())
        except ValueError:
            pass
        self.ui.post("titles", list(self.titles))

    def cleanup(self):
        pass


_UNAVAIL_RE = re.compile(
    r"Track \(?(\d+)\)? not available for stream"
    r"|downloadable data for track [^\[]*\[(\d+)\]: TIDAL: Track not found"
    r"|Error fetching track (\d+): TIDAL: Track not found")


def unavail_id(msg: str) -> str | None:
    m = _UNAVAIL_RE.search(msg)
    return next((g for g in m.groups() if g), None) if m else None


class _UiLogHandler(logging.Handler):
    def emit(self, record):
        try:
            tid = unavail_id(record.getMessage())
            if tid:
                _LOG_QUEUE.put(f"[NOTE] Track {tid} isn't streamable on Tidal right now. "
                               "It will be re-checked, then replaced with another version if possible.")
                return
            _LOG_QUEUE.put(f"[{record.levelname}] {self.format(record)}")
        except Exception:
            pass


# ======================================================================================
# Backend: everything that talks to streamrip / Tidal
# ======================================================================================
@dataclass
class DownloadJob:
    media_type: str  # track | album | artist | playlist
    item_id: str
    label: str
    row: str = ""
    status: str = "Queued"
    data: dict = field(default_factory=dict)
    done_ids: list = field(default_factory=list)  # songs already finished (kept across restarts)


@dataclass
class Suggestion:
    album: dict
    popularity: int
    because: set = field(default_factory=set)
    artist_id: object = None
    primary: str = ""
    pop_pct: float = 0.0
    match: int = 0
    score: float = 0.0
    disco: list = field(default_factory=list)  # the artist's whole discography (titles), for ownership re-checks


class Backend:
    def __init__(self, ui: "UiBridge"):
        self.ui = ui
        self.config = self._load_config()
        self.client: TidalClient | None = None
        self.img_cache: dict[str, bytes] = {}
        self.find_alternates = True
        self._last_used = 0.0
        self._http: aiohttp.ClientSession | None = None

    # ---------------- config / auth ----------------
    @staticmethod
    def _load_config() -> Config:
        path = DEFAULT_CONFIG_PATH
        if not os.path.isfile(path):
            set_user_defaults(path)
        try:
            return Config(path)
        except OutdatedConfigError:
            Config.update_file(path)
            return Config(path)

    def has_creds(self) -> bool:
        return bool(self.config.session.tidal.access_token)

    def persist_tokens(self):
        """Copy the (possibly refreshed) Tidal tokens from session -> file and save."""
        c, cf = self.config.session.tidal, self.config.file.tidal
        cf.user_id = c.user_id
        cf.country_code = c.country_code
        cf.access_token = c.access_token
        cf.refresh_token = c.refresh_token
        cf.token_expiry = c.token_expiry
        self.config.file.set_modified()
        self.config.save_file()

    async def ensure_client(self) -> TidalClient:
        if self.client and self.client.logged_in:
            # Tidal closes idle keep-alive sockets; start fresh after a quiet spell
            if time.time() - self._last_used > 45:
                try:
                    await self.client.session.close()
                except Exception:
                    pass
                self.client.session = await self.client.get_session(
                    verify_ssl=self.config.session.downloads.verify_ssl)
                self.client._update_authorization_from_config()
            self._last_used = time.time()
            return self.client
        if not self.has_creds():
            raise RuntimeError("Not logged in to Tidal. Click 'Log in to Tidal' first.")
        client = TidalClient(self.config)
        for attempt in range(3):
            try:
                await client.login()
                break
            except Exception as e:  # noqa: BLE001
                if not is_transient(e) or attempt == 2:
                    raise
                await asyncio.sleep(1 + attempt)
        self.client = client
        self._last_used = time.time()
        self.persist_tokens()
        return client

    async def device_login(self, on_link):
        """Tidal device-link login. on_link(url) is called on the Tk thread."""
        client = TidalClient(self.config)
        client.session = await client.get_session(
            verify_ssl=self.config.session.downloads.verify_ssl
        )
        device_code, uri = await client._get_device_code()
        link = uri if uri.startswith("http") else f"https://{uri}"
        self.ui.call(on_link, link)
        start = time.time()
        info: dict = {}
        while time.time() - start < 600:
            status, info = await client._get_auth_status(device_code)
            if status == 0:
                break
            if status == 2:
                await asyncio.sleep(4)
                continue
            raise RuntimeError("Tidal rejected the login. Try again.")
        else:
            raise RuntimeError("Login timed out (10 minutes).")

        c = self.config.session.tidal
        c.user_id = info["user_id"]
        c.country_code = info["country_code"]
        c.access_token = info["access_token"]
        c.refresh_token = info["refresh_token"]
        c.token_expiry = info["token_expiry"]
        self.persist_tokens()
        await client.session.close()
        self.client = None
        await self.ensure_client()
        return True

    async def logout(self):
        c = self.config.session.tidal
        c.access_token = c.refresh_token = c.user_id = ""
        c.token_expiry = "0"
        self.persist_tokens()
        if self.client and hasattr(self.client, "session"):
            await self.client.session.close()
        self.client = None

    # ---------------- browsing ----------------
    async def api(self, path: str, params: dict | None = None) -> dict:
        client = await self.ensure_client()
        return await client._api_request(path, params=params or {})

    async def search(self, media_type: str, query: str) -> list[dict]:
        # Call the endpoint directly: TidalClient.search() drops single-result searches.
        resp = await self.api(f"search/{media_type}s", {"query": query})
        return resp.get("items", [])

    async def artist(self, artist_id) -> dict:
        client = await self.ensure_client()
        return await client.get_metadata(str(artist_id), "artist")

    async def album(self, album_id) -> dict:
        client = await self.ensure_client()
        return await client.get_metadata(str(album_id), "album")

    async def image(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if url in self.img_cache:
            return self.img_cache[url]
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(keepalive_timeout=10, limit=8))
            self._img_sem = asyncio.Semaphore(8)
        data = None
        for _ in range(2):
            try:
                async with self._img_sem:
                    async with self._http.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                        if r.status != 200:
                            return None
                        data = await r.read()
                break
            except Exception:
                await asyncio.sleep(0.3)
        if data is None:
            return None
        self.img_cache[url] = data
        return data

    # ---------------- downloading ----------------
    def apply_download_settings(self, folder: str, quality: int, skip_history: bool,
                                source_subdirs: bool):
        s = self.config.session
        s.downloads.folder = folder
        s.downloads.source_subdirectories = source_subdirs
        s.tidal.quality = quality
        s.database.downloads_enabled = skip_history
        s.cli.progress_bars = True
        # keep these in the saved streamrip config too
        f = self.config.file
        f.downloads.folder = folder
        f.downloads.source_subdirectories = source_subdirs
        f.tidal.quality = quality
        f.database.downloads_enabled = skip_history
        f.set_modified()
        self.config.save_file()

    async def lookup_tracks(self, media_type, item_id, data, ids, album_of) -> dict:
        """id -> Tidal track dict, used to find replacements for unavailable tracks."""
        out: dict = {}
        if media_type == "track" and data:
            out[str(item_id)] = data
        albums = {album_of.get(t) for t in ids} - {None}
        if media_type == "album":
            albums.add(str(item_id))
        for aid in albums:
            try:
                alb = await self.album(aid)
                out.update({str(t["id"]): t for t in alb.get("tracks", [])})
            except Exception:  # noqa: BLE001
                pass
        return out

    async def find_alternate(self, track: dict) -> dict | None:
        """Find another, streamable Tidal version of a track (same ISRC, or same title/artist/length)."""
        title, artist = track.get("title", ""), item_artist(track)
        isrc, dur, tid = track.get("isrc"), track.get("duration") or 0, str(track.get("id"))
        try:
            cands = await self.search("track", f"{artist} {title}")
        except Exception:
            return None
        best, best_score = None, 0
        for c in cands:
            if str(c.get("id")) == tid or c.get("streamReady") is False or c.get("allowStreaming") is False:
                continue
            score = 0
            if isrc and c.get("isrc") == isrc:
                score = 100
            elif norm(c.get("title")) == norm(title) and norm(item_artist(c)).startswith(norm(artist)[:8]):
                if abs((c.get("duration") or 0) - dur) <= 3:
                    score = 50
            if c.get("version") != track.get("version") and score < 100:
                score -= 10  # avoid swapping in a live/remix version
            if score > best_score:
                best, best_score = c, score
        return best if best_score >= 40 else None

    # ---------------- suggestions ----------------
    async def suggest(self, library: dict, max_seeds: int, max_similar: int,
                      include_eps: bool, include_own_artists: bool, progress,
                      new_days: int = 90, new_singles: bool = True, plays: dict | None = None,
                      top_tracks: list | None = None, balance: float = 0.5, tidal_slots: int = 2):
        """library: {artist_display_name: set(normalised album titles)}

        Returns (suggestions, new_and_hot), each a list of Suggestion in "best for you" order.

        Ranking (why it isn't just "most popular"):
          * match    - how strongly an artist is tied to YOUR library: how many of your artists list it as
                       similar, how high it sits in those lists, and how much of each of your artists you own.
          * popularity is compared *within each of your artists' neighbourhoods* (percentile), so a great
                       rock pick isn't buried under rap simply because rap streams more on Tidal.
          * fair share - the final list is interleaved so every one of your top artists gets representation
                       proportional to how much of them you own; max 3 albums per suggested artist.
        """
        import datetime
        import math
        today = datetime.date.today()
        cutoff = (today - datetime.timedelta(days=max(1, new_days))).isoformat()
        today_s = today.isoformat()

        def is_new(alb):
            d = alb.get("releaseDate") or ""
            return cutoff <= d[:10] <= today_s

        owned_titles: dict = defaultdict(set)  # album title -> artists who have it
        for a, albums in library.items():
            for t in albums:
                owned_titles[t].add(norm(a))
        owned_artists = {norm(a) for a in library}

        index = OwnedIndex(library)

        def is_owned(artist_name: str, title_n: str) -> bool:
            return bool(index.owned_ids(artist_name, [{"id": "x", "title": title_n, "artist": {"name": artist_name}}]))

        skip = {norm("Various Artists"), norm("Various"), norm("Soundtrack"), norm("Unknown Artist"), ""}
        plays = dict(plays or {})
        top_tracks = [t for t in (top_tracks or []) if t.get("artist") and t.get("title")]
        recent_cut = time.time() - 60 * 86400
        if top_tracks:
            # what you actually listen to: song plays (recent ones count 1.5x), folded into each artist's score
            for t in top_tracks:
                plays[t["artist"]] = plays.get(t["artist"], 0) + 2 * t["plays"] * (1.5 if t.get("last", 0) >= recent_cut else 1)
        use_plays = any(v > 0 for v in plays.values())
        # what you PLAY decides your starting artists (when Plex gives us play counts); otherwise what you own
        seeds = sorted(((a, t) for a, t in library.items() if norm(a) not in skip),
                       key=lambda kv: ((plays.get(kv[0], 0) if use_plays else 0), len(kv[1])),
                       reverse=True)[:max_seeds]
        if use_plays:
            seed_weight = {a: 1.0 + 0.5 * math.log(len(t)) + 1.2 * math.log1p(plays.get(a, 0)) for a, t in seeds}
            top = [a for a, _ in seeds[:5]]
            progress("Using your Plex play counts — most played: " + ", ".join(top), 0)
        else:
            seed_weight = {a: 1.0 + math.log(len(t)) for a, t in seeds}  # 1 album -> 1.0, 30 albums -> 4.4
        sem = asyncio.Semaphore(8)
        cat = Catalog(self, getattr(self, "deezer", None), tidal_slots=tidal_slots)

        def akey(artist: dict) -> str:
            return "n:" + norm(artist.get("name"))

        # 1) find each of your artists (Tidal, or Deezer while Tidal is rate-limiting) ---------------------
        async def find_seed(name):
            async with sem:
                return name, await cat.find_artist(name)

        progress("Matching your artists…", 0)
        seed_hits = []  # (library name, artist)
        tasks = [find_seed(n) for n, _ in seeds]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            name, r = await coro
            if r:
                seed_hits.append((name, r))
            progress(f"Matching your artists… {i}/{len(tasks)}", 25 * i / max(len(tasks), 1))

        # 2) similar artists, weighted by rank in each list and by how much of that seed you own ---------
        affinity: dict = defaultdict(lambda: defaultdict(float))  # artist key -> seed name -> score
        info: dict = {}
        rank_in: dict = defaultdict(dict)  # seed -> artist key -> rank

        async def get_similar(name, seed):
            async with sem:
                return name, seed, await cat.similar(seed)

        tasks = [get_similar(n, s) for n, s in seed_hits]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            name, seed, items = await coro
            for rank, a in enumerate(items[:25]):
                if not a.get("name"):
                    continue
                if not include_own_artists and norm(a.get("name")) in owned_artists:
                    continue
                k = akey(a)
                affinity[k][name] += seed_weight[name] / (1.0 + 0.15 * rank)
                rank_in[name].setdefault(k, rank)
                info.setdefault(k, a)
            progress(f"Finding similar artists… {i}/{len(tasks)}", 25 + 25 * i / max(len(tasks), 1))

        # 2b) songs you play the most: artists that turn up in each song's "radio" ---------------------
        songs = sorted(top_tracks, key=lambda t: t["plays"] * (1.5 if t.get("last", 0) >= recent_cut else 1),
                       reverse=True)[:15]
        if songs:
            progress("Your most-played songs: " + ", ".join(f"“{t['title']}”" for t in songs[:4])
                     + (" …" if len(songs) > 4 else ""), 50)

        async def get_radio(t):
            async with sem:
                return t, await cat.track_radio(t)

        tasks = [get_radio(t) for t in songs]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            t, items = await coro
            label = f"♪ {t['title']}"
            seed_weight[label] = 1.0 + 1.4 * math.log1p(t["plays"] * (1.5 if t.get("last", 0) >= recent_cut else 1))
            for rank, tr in enumerate(items[:40]):
                a = tr.get("artist") or ((tr.get("artists") or [None])[0]) or {}
                name = a.get("name")
                if not name or norm(name) == norm(t["artist"]):
                    continue
                if not include_own_artists and norm(name) in owned_artists:
                    continue
                k = akey(a)
                affinity[k][label] += seed_weight[label] / (1.0 + 0.12 * rank)
                rank_in[label].setdefault(k, rank)
                info.setdefault(k, a)
            progress(f"Finding music like your most-played songs… {i}/{len(tasks)}", 50)

        if include_own_artists:
            for name, s in seed_hits:
                k = akey(s)
                affinity[k][name] += seed_weight[name] * 0.8
                rank_in[name][k] = 0
                info.setdefault(k, s)

        def total_aff(k):
            return sum(affinity[k].values())

        def primary_seed(k):
            return max(affinity[k].items(), key=lambda kv: kv[1])[0]

        # choose which similar artists to look at: every seed's closest few first (fair share),
        # then fill up by overall match - never by popularity.
        chosen: list = []
        seeds_all = [n for n in rank_in if rank_in[n]]
        if seeds_all and affinity:
            per_seed = max(2, math.ceil(max_similar / len(seeds_all)))
            for name in seeds_all:
                for k in sorted(rank_in[name], key=rank_in[name].get)[:per_seed]:
                    if k not in chosen:
                        chosen.append(k)
            for k in sorted(affinity, key=total_aff, reverse=True):
                if len(chosen) >= max_similar + len(seeds_all):
                    break
                if k not in chosen:
                    chosen.append(k)

        # 3) albums of those artists -------------------------------------------------------------------
        async def get_albums(k):
            async with sem:
                return k, await cat.albums(info[k], include_eps)

        cand: dict = {}      # key -> Suggestion (For you)
        new_hot: dict = {}   # key -> Suggestion (New & Hot)

        def add(store, alb, k, reasons, artist_fallback):
            artist_name = item_artist(alb) or artist_fallback
            key = (norm(artist_name), norm(alb.get("title")))
            if not key[1] or is_owned(artist_name, key[1]):
                return
            pop = int(alb.get("popularity") or 0)
            cur = store.get(key)
            if cur is None or pop > cur.popularity:
                sug = Suggestion(alb, pop, set(reasons) | (cur.because if cur else set()))
                sug.artist_id = k
                store[key] = sug
            else:
                cur.because |= set(reasons)

        disco: dict = {}

        tasks = [get_albums(k) for k in chosen]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            k, albums = await coro
            seeds_of = sorted(affinity[k], key=affinity[k].get, reverse=True)
            disco[k] = [a.get("title") for a in albums if a.get("title")]
            # ownership is judged against the artist's WHOLE discography (finds renamed artists like "Ye")
            have = index.owned_ids(info[k].get("name", ""), albums)
            for alb in albums:
                if str(alb.get("id")) in have:
                    continue
                add(cand, alb, k, seeds_of, info[k].get("name", ""))
                if is_new(alb):
                    add(new_hot, alb, k, {f"Similar to {x}" for x in seeds_of[:3]}, info[k].get("name", ""))
            progress(f"Collecting albums… {i}/{len(tasks)}", 50 + 35 * i / max(len(tasks), 1))

        # 4) New & Hot from your own artists ------------------------------------------------------------
        async def get_recent(name, seed):
            async with sem:
                return name, seed, await cat.albums(seed, new_singles)

        tasks = [get_recent(n, s) for n, s in seed_hits]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            name, seed, albums = await coro
            k = akey(seed)
            disco.setdefault(k, [a.get("title") for a in albums if a.get("title")])
            have = index.owned_ids(name, albums) | index.owned_ids(seed.get("name", ""), albums)
            for alb in albums:
                if is_new(alb) and str(alb.get("id")) not in have:
                    add(new_hot, alb, k, {f"New from {name} (in your library)"}, seed.get("name", ""))
            progress(f"Checking new releases… {i}/{len(tasks)}", 85 + 15 * i / max(len(tasks), 1))

        for sug in list(cand.values()) + list(new_hot.values()):
            sug.disco = disco.get(sug.artist_id, [])
        own_ids = {akey(s) for _, s in seed_hits}
        out = self._rank(list(cand.values()), affinity, own_ids, primary_seed, seed_weight, per_artist=3,
                         balance=balance)
        hot = self._rank(list(new_hot.values()), affinity, own_ids, primary_seed, seed_weight, per_artist=2,
                         own_boost=True, balance=balance)
        await cat.close()
        progress(f"Found {len(out)} suggestions and {len(hot)} new releases "
                 f"from {len(seed_hits)} of your artists{cat.source_note()}.", 100)
        return out, hot

    @staticmethod
    def _rank(items, affinity, own_ids, primary_seed, seed_weight, per_artist=3, own_boost=False, balance=0.5):
        """Score = match x within-neighbourhood popularity, then a fair-share interleave across your artists."""
        if not items:
            return []
        max_aff = max((sum(affinity[s.artist_id].values()) for s in items if s.artist_id in affinity),
                      default=1.0) or 1.0

        # keep each artist's best few albums only (stops prolific artists flooding the list)
        by_artist: dict = defaultdict(list)
        for s in items:
            by_artist[s.artist_id].append(s)
        kept = []
        for lst in by_artist.values():
            lst.sort(key=lambda s: s.popularity, reverse=True)
            kept += lst[:per_artist]

        # popularity percentile inside each "neighbourhood" (the seed the artist is most tied to)
        groups: dict = defaultdict(list)
        for s in kept:
            if own_boost and s.artist_id in own_ids:
                s.primary = "__own__"
            elif s.artist_id in affinity and affinity[s.artist_id]:
                s.primary = primary_seed(s.artist_id)
            else:
                s.primary = "__other__"
            groups[s.primary].append(s)
        for lst in groups.values():
            lst.sort(key=lambda s: s.popularity)
            n = len(lst)
            for i, s in enumerate(lst):
                s.pop_pct = (i + 1) / n if n > 1 else 1.0

        for s in kept:
            if own_boost and s.artist_id in own_ids:
                m = 1.0
            else:
                m = math.sqrt(sum(affinity[s.artist_id].values()) / max_aff) if s.artist_id in affinity else 0.2
            s.match = int(round(100 * m))
            # popularity: half "popular within this neighbourhood", half Tidal/Deezer popularity overall
            pop = 0.5 * s.pop_pct + 0.5 * min(1.0, (s.popularity or 0) / 100)
            b = max(0.0, min(1.0, balance))  # 0 = most popular, 1 = closest to what you listen to
            s.score = b * m + (1 - b) * pop

        # fair-share interleave: each neighbourhood's quota grows with how much of that artist you own
        weight = {g: (seed_weight.get(g, 1.0) if g not in ("__own__",) else 6.0) for g in groups}
        used: dict = defaultdict(int)
        remaining = sorted(kept, key=lambda s: s.score, reverse=True)
        ordered = []
        while remaining:
            best_i, best_v = 0, -1.0
            for i, s in enumerate(remaining[:400]):
                v = s.score / (1.0 + used[s.primary] / weight.get(s.primary, 1.0))
                if v > best_v:
                    best_i, best_v = i, v
            s = remaining.pop(best_i)
            used[s.primary] += 1
            ordered.append(s)
        return ordered


# ======================================================================================
# Your library, album by album: {artist, title, tracks, year, genres, key, path, songs, plays, last, fmt}.
# Everything else (owned checks, suggestions, incomplete albums, duplicates) is derived from this.
# ======================================================================================
_DISC_DIR = re.compile(r"^(cd|dis[ck]|disc ?\d|side)\s*[\da-z]?\d*$", re.I)
_TRACKNO = re.compile(r"^\s*(\d{1,2}[-.])?\d{1,3}\s*[-._)]*\s*")


def album_record(artist, title, **kw) -> dict:
    rec = {"artist": artist or "", "title": title or "", "tracks": 0, "year": None, "genres": [], "key": None,
           "path": None, "songs": [], "plays": 0, "last": 0, "fmt": ""}
    rec.update(kw)
    return rec


def details_to_library(details: list) -> tuple[dict, dict]:
    """({artist: set(normalised album titles)}, {artist: listening score}). The score is total plays, with
    plays from albums you listened to in the last 60 days counting 1.5x."""
    lib: dict = defaultdict(set)
    plays: dict = defaultdict(float)
    recent = time.time() - 60 * 86400
    for a in details:
        if a["artist"] and a["title"]:
            lib[a["artist"]].add(norm(a["title"]))
            if a.get("plays"):
                plays[a["artist"]] += a["plays"] * (1.5 if (a.get("last") or 0) >= recent else 1.0)
    return dict(lib), dict(plays)


def _song_from_filename(name: str) -> str:
    base = os.path.splitext(name)[0]
    return _TRACKNO.sub("", base, count=1).strip() or base


def scan_library_details(folder: str, progress) -> list:
    """One record per album folder, from tags (folder names as fallback). Disc folders (CD1, Disc 2) are
    counted with their album."""
    groups: dict = {}
    n = 0
    for root, _dirs, names in os.walk(folder):
        audio = sorted(x for x in names if os.path.splitext(x)[1].lower() in AUDIO_EXTS)
        if not audio:
            continue
        album_dir = os.path.dirname(root) if _DISC_DIR.match(os.path.basename(root)) else root
        artist = album = genre = year = None
        try:
            f = mutagen.File(os.path.join(root, audio[0]), easy=True)
            if f is not None and f.tags is not None:
                tags = f.tags
                artist = (tags.get("albumartist") or tags.get("artist") or [None])[0]
                album = (tags.get("album") or [None])[0]
                genre = (tags.get("genre") or [None])[0]
                year = ((tags.get("date") or tags.get("originaldate") or [""])[0] or "")[:4] or None
        except Exception:  # noqa: BLE001
            pass
        album = album or os.path.basename(album_dir)
        artist = artist or os.path.basename(os.path.dirname(album_dir))
        if not (artist and album):
            continue
        primary = re.split(r" feat\.? | ft\.? ", artist, flags=re.I)[0].strip() or artist
        key = (album_dir, norm(primary), norm(album))
        rec = groups.get(key)
        if rec is None:
            rec = groups[key] = album_record(primary, album, path=album_dir, year=year,
                                             genres=[g.strip() for g in re.split(r"[;/,]", genre or "") if g.strip()],
                                             fmt=os.path.splitext(audio[0])[1].lstrip(".").upper())
        rec["tracks"] += len(audio)
        rec["songs"] += [_song_from_filename(x) for x in audio]
        n += len(audio)
        if len(groups) % 100 == 0:
            progress(f"Scanning library… {n} files", 0)
    return list(groups.values())


def load_csv_details(path: str, progress) -> list:
    """Read a Plex library export (ExportTools, Tautulli, etc.) or any CSV with artist/album columns.

    Plex ExportTools files are hierarchical: the artist and album columns are only filled on the
    first row of each group, so the last-seen values are carried down. Track rows are counted per album.
    """
    import csv
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    recs: dict = {}
    with open(path, encoding="utf-8-sig", newline="", errors="replace") as fh:
        header = fh.readline()
        fh.seek(0)
        delim = max(",;\t|", key=header.count)  # standard CSV quoting; just pick the delimiter
        reader = csv.DictReader(fh, delimiter=delim)
        cols = {c.strip().casefold(): c for c in (reader.fieldnames or [])}

        def col(*names):
            for n in names:
                if n and n.casefold() in cols:
                    return cols[n.casefold()]
            return None

        if col("albums.title"):  # Plex ExportTools "Music" export, artist level
            c_type, c_title = col("type"), col("title")
            c_album, c_album_artist = col("albums.title"), col("albums.parentTitle")
            c_akey, c_year, c_genre = col("albums.ratingKey"), col("albums.year"), col("albums.genres", "albums.genre")
            c_song, c_loc = col("albums.tracks.title"), col("albums.tracks.locations")
            c_tkey = col("albums.tracks.ratingKey")
            c_codec, c_rate = col("albums.tracks.media.audioCodec"), col("albums.tracks.media.bitrate")
            artist = None
            rec = None
            for i, row in enumerate(reader, 1):
                if row.get(c_title) and (not c_type or row.get(c_type) == "artist"):
                    artist = row[c_title]
                if row.get(c_album):
                    album_artist = (row.get(c_album_artist) if c_album_artist else None) or artist
                    k = (row.get(c_akey) if c_akey else None) or f"{album_artist}|{row[c_album]}"
                    rec = recs.get(k)
                    if rec is None and album_artist:
                        g = (row.get(c_genre) or "") if c_genre else ""
                        rec = recs[k] = album_record(album_artist, row[c_album],
                                                     year=((row.get(c_year) or "")[:4] or None) if c_year else None,
                                                     key=(row.get(c_akey) or None) if c_akey else None,
                                                     genres=[x.strip() for x in re.split(r"[;,]", g) if x.strip()])
                if rec is not None and ((c_tkey and row.get(c_tkey)) or (c_song and row.get(c_song))):
                    rec["tracks"] += 1
                    if c_song and row.get(c_song):
                        rec["songs"].append(row[c_song])
                    if c_loc and row.get(c_loc) and not rec["path"]:
                        rec["path"] = os.path.dirname(row[c_loc].split(";")[0].strip()) or None
                    if not rec["fmt"] and c_codec and row.get(c_codec):
                        rec["fmt"] = row[c_codec].upper() + (f" {row[c_rate]}k" if c_rate and row.get(c_rate)
                                                              and row[c_codec].lower() not in ("flac", "alac") else "")
                if i % 5000 == 0:
                    progress(f"Reading Plex export… {i} rows", 0)
        else:  # flat CSV: one row per track or album
            c_artist = col("album artist", "albumartist", "album_artist", "grandparentTitle",
                           "tracks.grandparentTitle", "parentTitle" if col("grandparentTitle") else "",
                           "artist", "artist name", "artists")
            c_album = col("album", "album title", "album_title", "albums.tracks.parentTitle",
                          "tracks.parentTitle", "parentTitle" if c_artist != col("parentTitle") else "",
                          "release", "title" if col("type") else "")
            if not c_artist or not c_album:
                raise RuntimeError("Couldn't find artist and album columns in that file. Expected a Plex "
                                   "export, or a CSV with 'Artist' and 'Album' columns.")
            c_song = col("track", "track title", "song", "name", "title" if c_album != col("title") else "")
            c_year, c_genre = col("year", "album year", "date"), col("genre", "genres")
            for i, row in enumerate(reader, 1):
                a, al = (row.get(c_artist) or "").strip(), (row.get(c_album) or "").strip()
                if a and al:
                    k = (norm(a), norm(al))
                    rec = recs.get(k)
                    if rec is None:
                        rec = recs[k] = album_record(a, al, year=((row.get(c_year) or "")[:4] or None) if c_year else None,
                                                     genres=[x.strip() for x in re.split(r"[;,/]", row.get(c_genre) or "")
                                                             if x.strip()] if c_genre else [])
                    if c_song and row.get(c_song):
                        rec["tracks"] += 1
                        rec["songs"].append(row[c_song])
                if i % 5000 == 0:
                    progress(f"Reading file… {i} rows", 0)
    return list(recs.values())


def load_library_details(path: str, progress) -> list:
    if os.path.isfile(path):
        return load_csv_details(path, progress)
    return scan_library_details(path, progress)


def scan_library(folder: str, progress) -> dict:
    return details_to_library(scan_library_details(folder, progress))[0]


def load_library_csv(path: str, progress) -> dict:
    return details_to_library(load_csv_details(path, progress))[0]


def load_library(path: str, progress) -> dict:
    return details_to_library(load_library_details(path, progress))[0]


def same_song(a: str, b: str) -> bool:
    """Song titles that are the same song ("STARS" vs a file named "01 ¥$ - STARS")."""
    x, y = norm(a), norm(b)
    if not x or not y:
        return False
    if x == y:
        return True
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    return len(short) >= 4 and long_.endswith(short)


def read_song_titles(folder: str) -> list:
    """Song titles from the tags of the audio files in one album folder (and its disc folders)."""
    out = []
    for root, _dirs, names in os.walk(folder):
        if root != folder and not _DISC_DIR.match(os.path.basename(root)):
            continue
        for n in sorted(names):
            if os.path.splitext(n)[1].lower() not in AUDIO_EXTS:
                continue
            title = None
            try:
                f = mutagen.File(os.path.join(root, n), easy=True)
                if f is not None and f.tags is not None:
                    title = (f.tags.get("title") or [None])[0]
            except Exception:  # noqa: BLE001
                pass
            out.append(title or _song_from_filename(n))
    return out


def map_library_path(path: str | None, roots: list) -> str | None:
    """A folder path as Plex sees it (/media/music/Artist - Album) -> the same folder inside this container,
    found by trying its last 1-3 parts under each of the roots (your music folder)."""
    if not path:
        return None
    if os.path.isdir(path):
        return path
    parts = [x for x in re.split(r"[\\/]", path) if x]
    for root in roots:
        if not root:
            continue
        for k in (1, 2, 3):
            if len(parts) >= k:
                cand = os.path.join(root, *parts[-k:])
                if os.path.isdir(cand):
                    return cand
    return None


def partial_albums(records: list, releases: list) -> list:
    """Albums you only partly have: [(record, release, have, total)]. Compared with the closest edition -
    the one with the fewest songs that is still more than you have; an edition with exactly your count
    means the album is complete."""
    out = []
    fullest: dict = {}  # an album you have twice (a full copy and a 1-song copy) counts as its fullest copy
    for rec in records:
        n = norm(rec.get("title"))
        if n and int(rec.get("tracks") or 0) > int(fullest.get(n, {}).get("tracks") or 0):
            fullest[n] = rec
    for n, rec in fullest.items():
        have = int(rec.get("tracks") or 0)
        if have <= 0:
            continue
        cands = [r for r in releases if norm(r.get("title")) == n] or \
                [r for r in releases if same_title(n, norm(r.get("title")))]
        counts = [(int(r.get("numberOfTracks") or 0), r) for r in cands]
        counts = [(c, r) for c, r in counts if c > 0]
        if not counts or any(c == have for c, _ in counts):
            continue
        bigger = sorted(((c, r) for c, r in counts if c > have), key=lambda x: (x[0], -(x[1].get("popularity") or 0)))
        if not bigger:
            continue  # you have more songs than any edition (a bonus-track version) - that's complete
        total, rel = bigger[0]
        out.append((rec, rel, have, total))
    return out


_DUP_SKIP = None


def find_duplicates(details: list) -> list:
    """Albums that are in your library more than once (same artist - or an alias of them - and the same
    album, ignoring edition words like Deluxe / Remastered). Read-only: just a report."""
    global _DUP_SKIP
    if _DUP_SKIP is None:
        _DUP_SKIP = {norm(x) for x in ("Various Artists", "Various", "Unknown Artist", "VA")}
    by_title: dict = defaultdict(list)
    for r in details:
        t = norm(r.get("title"))
        if t and r.get("artist"):
            by_title[t].append(r)
    titles_of: dict = defaultdict(set)
    for r in details:
        titles_of[norm(r.get("artist"))].add(norm(r.get("title")))

    def words(name: str) -> list:
        return [w for w in re.split(r"[^\w]+", name.casefold()) if w]

    def related(ra: str, rb: str) -> bool:
        a, b = norm(ra), norm(rb)
        if a == b:
            return True
        if a in _DUP_SKIP or b in _DUP_SKIP:
            return False
        wa, wb = words(ra), words(rb)
        short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
        if short and long_[:len(short)] == short and len("".join(short)) >= 4:
            return True  # "Kanye West" and "Kanye West & JAY-Z"
        return len(titles_of[a] & titles_of[b]) >= 3  # "Ye" and "Kanye West" share several albums

    groups = []
    generic = _generic_titles()
    for t, recs in by_title.items():
        if len(recs) < 2:
            continue
        clusters: list = []
        for r in recs:
            na = norm(r["artist"])
            for c in clusters:
                if any(related(r["artist"], x["artist"]) for x in c):
                    if na != norm(c[0]["artist"]) and t in generic:
                        continue  # "Greatest Hits" by two different names isn't a duplicate
                    c.append(r)
                    break
            else:
                clusters.append([r])
        for c in clusters:
            if len(c) < 2:
                continue
            counts = {x.get("tracks") for x in c}
            same = len(counts) == 1 and len({x.get("year") for x in c}) == 1
            groups.append({"artist": c[0]["artist"], "title": c[0]["title"], "exact": same,
                           "copies": [{k: x.get(k) for k in ("artist", "title", "tracks", "year", "key", "path", "fmt")}
                                      for x in sorted(c, key=lambda x: -(x.get("tracks") or 0))]})
    groups.sort(key=lambda g: (g["artist"].casefold(), g["title"].casefold()))
    return groups


# ======================================================================================
# Plex (READ-ONLY). This class can only send GET requests: there is no code path that
# creates, edits, deletes, rescans or plays anything on your Plex server.
# ======================================================================================
class PlexReadOnly:
    def __init__(self, url: str, token: str):
        self.url = (url or "").strip().rstrip("/")
        if self.url and not re.match(r"^https?://", self.url):
            self.url = "http://" + self.url
        self.token = (token or "").strip()

    def _ssl_ctx(self):
        import ipaddress
        import ssl
        import urllib.parse
        host = urllib.parse.urlparse(self.url).hostname or ""
        try:
            private = host == "localhost" or ipaddress.ip_address(host).is_private
        except ValueError:
            private = host.endswith(".local")
        if private:  # local servers use self-signed certificates
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        return None

    def _get(self, path: str, params: dict | None = None) -> dict:
        import urllib.parse
        import urllib.request
        q = urllib.parse.urlencode(params or {})
        req = urllib.request.Request(f"{self.url}{path}" + (f"?{q}" if q else ""), method="GET", headers={
            "Accept": "application/json", "X-Plex-Token": self.token,
            "X-Plex-Product": APP_NAME, "X-Plex-Client-Identifier": "tidalrip-gui-readonly"})
        try:
            with urllib.request.urlopen(req, timeout=20, context=self._ssl_ctx()) as r:
                return json.loads(r.read().decode("utf-8")).get("MediaContainer", {})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise RuntimeError("Plex rejected the token (401). Copy a fresh X-Plex-Token and try again.")
            raise RuntimeError(f"Plex returned HTTP {e.code}.")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Can't reach Plex at {self.url} ({e.reason}). Check the address and that "
                               "Plex is running.")

    def server_name(self) -> str:
        return self._get("/").get("friendlyName", "Plex")

    def music_sections(self) -> list[dict]:
        dirs = self._get("/library/sections").get("Directory", [])
        return [{"key": str(d.get("key")), "title": d.get("title", "Music")} for d in dirs if d.get("type") == "artist"]

    def albums(self, section_key: str, progress=None) -> list[dict]:
        out, start, size = [], 0, 500
        while True:
            mc = self._get(f"/library/sections/{section_key}/all",
                           {"type": 9, "X-Plex-Container-Start": start, "X-Plex-Container-Size": size})
            items = mc.get("Metadata", []) or []
            for m in items:
                out.append(album_record(m.get("parentTitle") or "", m.get("title") or "",
                                        year=str(m["year"]) if m.get("year") else None,
                                        tracks=int(m.get("leafCount") or 0), key=str(m.get("ratingKey") or "") or None,
                                        genres=[g.get("tag") for g in (m.get("Genre") or []) if g.get("tag")],
                                        plays=int(m.get("viewCount") or 0), last=int(m.get("lastViewedAt") or 0)))
            total = int(mc.get("totalSize", len(out)) or len(out))
            if progress:
                progress(f"Reading Plex… {len(out)}/{total} albums", 0)
            start += size
            if not items or start >= total:
                return out

    def machine_id(self) -> str:
        return self._get("/").get("machineIdentifier", "")

    def album_tracks(self, key: str) -> list[dict]:
        """One album's songs (read-only): [{title, no, disc, file}]."""
        out = []
        for m in self._get(f"/library/metadata/{int(key)}/children").get("Metadata", []) or []:
            part = ((m.get("Media") or [{}])[0].get("Part") or [{}])[0]
            out.append({"title": m.get("title") or "", "no": m.get("index"), "disc": m.get("parentIndex"),
                        "file": part.get("file")})
        return out

    def web_link(self, machine: str, key: str) -> str:
        import urllib.parse
        return (f"{self.url}/web/index.html#!/server/{machine}/details?key="
                + urllib.parse.quote(f"/library/metadata/{key}", safe=""))

    def library(self, section_key: str, progress=None) -> dict:
        return self.library_with_plays(section_key, progress)[0]

    def top_tracks(self, section_key: str, limit: int = 200) -> list[dict]:
        """Your most-played songs (read-only): [{title, artist, album, plays, last}], most played first."""
        mc = self._get(f"/library/sections/{section_key}/all",
                       {"type": 10, "sort": "viewCount:desc", "X-Plex-Container-Start": 0,
                        "X-Plex-Container-Size": limit})
        out = []
        for m in mc.get("Metadata", []) or []:
            plays = int(m.get("viewCount") or 0)
            if plays <= 0:
                continue
            out.append({"title": m.get("title") or "", "artist": m.get("grandparentTitle") or m.get("originalTitle") or "",
                        "album": m.get("parentTitle") or "", "plays": plays, "last": int(m.get("lastViewedAt") or 0)})
        out.sort(key=lambda t: t["plays"], reverse=True)
        return out

    def library_with_plays(self, section_key: str, progress=None) -> tuple[dict, dict]:
        """({artist: set(album titles)}, {artist: listening score}). The score is total plays, with plays
        from albums you listened to in the last 60 days counting 1.5x."""
        return details_to_library(self.albums(section_key, progress))


# ======================================================================================
# Fill the gaps: albums by artists you already have that aren't in your library
# ======================================================================================
_LIVE_RE = re.compile(r"\b(live|unplugged|in concert|on stage|at the [a-z]+ (?:hall|theatre|theater|arena|bowl))\b", re.I)
_COMP_RE = re.compile(r"\b(greatest hits|best of|the very best|collection|anthology|essentials?|hits)\b", re.I)


def _fmt_eta(sec: float) -> str:
    if sec < 60:
        return "under a minute"
    m = round(sec / 60)
    return f"about {m} min" if m < 90 else f"about {m / 60:.1f} hours"


async def scan_gaps(backend, library: dict, artists: list[str], opts: dict, on_result, progress, cancel,
                    details: dict | None = None, tidal_slots: int = 2, fresh: bool = False):
    """For each artist: find them, list their releases and report the ones you don't own plus the ones you only
    partly have. Tidal and Deezer share the work (see Catalog), and everything is cached, so a re-check of
    artists looked at in the last few days is instant."""
    cat = Catalog(backend, getattr(backend, "deezer", None), tidal_slots=tidal_slots, fresh=fresh)
    index = OwnedIndex(library)
    sem = asyncio.Semaphore(10)
    done = 0
    t0 = time.time()
    total = len(artists)

    async def one(name):
        nonlocal done
        if cancel.is_set():
            return
        async with sem:
            if cancel.is_set():
                return
            try:
                artist = await cat.find_artist(name)
                releases = await cat.albums(artist, opts["eps"]) if artist else []
                source = "deezer" if artist and str(artist.get("id", "")).startswith("dz:") else "tidal"
            except Exception as e:  # noqa: BLE001
                done += 1
                on_result({"artist": name, "status": f"error: {friendly_error(e)}", "missing": [], "owned": 0})
                return
            recs = (details or {}).get(name, [])
            need = _partial_lookups(recs, releases)
            if need:
                later.append((name, recs, releases, need))
            partial = _partials(recs, releases)
        owned = library.get(name, set())
        have_ids = index.owned_ids(name, releases)
        best: dict = {}
        for r in releases:
            t = r.get("title") or ""
            if opts["hide_live"] and (_LIVE_RE.search(t) or _LIVE_RE.search(r.get("version") or "")):
                continue
            if opts["hide_comp"] and (_COMP_RE.search(t) or (r.get("type") or "").upper() == "COMPILATION"):
                continue
            n = norm(t)
            if not n or str(r.get("id")) in have_ids:
                continue
            cur = best.get(n)  # several versions of one album (explicit/clean, deluxe): keep the best
            score = (bool(r.get("explicit")), r.get("popularity") or 0)
            if cur is None or score > (bool(cur.get("explicit")), cur.get("popularity") or 0):
                best[n] = r
        missing = sorted(best.values(), key=lambda r: r.get("releaseDate") or "", reverse=True)
        done += 1
        res = {"artist": name, "tidal": artist, "owned": len(owned), "missing": missing, "source": source,
               "partial": partial, "checked": time.time(), "status": "ok" if artist else "not found on Tidal or Deezer"}
        results[name] = res
        on_result(res)
        if done % 3 == 0 or done == total:
            el = time.time() - t0
            left = (el / done) * (total - done) if done else 0
            progress(f"Checked {done:,} of {total:,} artists" + (f" · {_fmt_eta(left)} left" if done < total and el > 3 else ""),
                     100 * done / max(total, 1))
        if done % 50 == 0:
            await asyncio.to_thread(cat.cache.save)

    later: list = []
    results: dict = {}
    await asyncio.gather(*(one(a) for a in artists))

    # 2nd pass: song counts for albums you own that came from Deezer (for "Incomplete albums")
    if later and not cancel.is_set():
        n2 = 0
        sem2 = asyncio.Semaphore(4)

        async def counts(name, recs, releases, need):
            nonlocal n2
            if cancel.is_set():
                return
            async with sem2:
                if cancel.is_set():
                    return
                await _fill_counts(cat, need)
            n2 += 1
            res = results.get(name)
            if res:
                part = _partials(recs, releases)
                if part != res["partial"]:
                    on_result({**res, "partial": part})
            if n2 % 5 == 0 or n2 == len(later):
                progress(f"Checked {done:,} artists · now comparing song counts for incomplete albums… "
                         f"{n2}/{len(later)}", 100 * n2 / len(later))

        await asyncio.gather(*(counts(*x) for x in later))
    await cat.close()
    el = time.time() - t0
    progress("Stopped." if cancel.is_set() else
             f"Done — checked {done:,} artists in {_fmt_eta(el) if el >= 60 else f'{el:.0f}s'}{cat.source_note()}.", 100)


def _partial_lookups(records: list, releases: list) -> list:
    """Deezer discography lists have no song counts: the editions that need one looked up (owned titles only)."""
    titles = {norm(r.get("title")) for r in records if r.get("tracks")}
    return [r for r in releases if not r.get("numberOfTracks") and not r.get("_nt")
            and str(r.get("id", "")).startswith("dz:")
            and any(norm(r.get("title")) == t or same_title(t, norm(r.get("title"))) for t in titles)][:12]


async def _fill_counts(cat: "Catalog", releases: list):
    for r in releases:
        try:
            d = await cat.dz._get(f"/album/{str(r['id'])[3:]}")
            r["numberOfTracks"] = d.get("nb_tracks") or None
        except Exception:  # noqa: BLE001
            pass
        r["_nt"] = 1  # looked up (don't ask again while this discography is cached)
        cat.cache.dirty = True


def _partials(records: list, releases: list) -> list:
    """Incomplete albums for one artist, from the song counts we have."""
    if not records or not releases:
        return []
    out = []
    for rec, rel, have, total in partial_albums(records, releases):
        out.append({"title": rec["title"], "lib_artist": rec["artist"], "year": rec.get("year"), "have": have,
                    "total": total, "key": rec.get("key"), "path": rec.get("path"),
                    "album": {k: v for k, v in rel.items() if not k.startswith("_")}})
    out.sort(key=lambda x: (x["have"] / x["total"], x["total"]), reverse=True)
    return out


# ======================================================================================
# File naming (writes streamrip's own [filepaths] settings, so the CLI uses them too)
# ======================================================================================
NAMING_PRESETS = [
    ("Album folders right in your music folder  (Artist - Album (Year) › 01 - Title)",
     "{albumartist} - {title} ({year})", "{tracknumber:02} - {title}{explicit}"),
    ("Plex / Jellyfin  (Artist › Album (Year) › 01 - Title)",
     "{albumartist}/{title} ({year})", "{tracknumber:02} - {title}{explicit}"),
    ("Artist › Album › 01. Title",
     "{albumartist}/{title}", "{tracknumber:02}. {title}"),
    ("Artist - Album (Year)  in one folder",
     "{albumartist} - {title} ({year})", "{tracknumber:02}. {artist} - {title}{explicit}"),
    ("Audiophile  (… [24B-96kHz])",
     "{albumartist}/{title} ({year}) [{container}] [{bit_depth}B-{sampling_rate}kHz]",
     "{tracknumber:02}. {title}{explicit}"),
    ("streamrip default",
     "{albumartist} - {title} ({year}) [{container}] [{bit_depth}B-{sampling_rate}kHz]",
     "{tracknumber:02}. {artist} - {title}{explicit}"),
]
FOLDER_KEYS = ["albumartist", "title", "year", "container", "bit_depth", "sampling_rate", "albumcomposer", "id"]
TRACK_KEYS = ["tracknumber", "title", "artist", "albumartist", "explicit", "composer", "albumcomposer", "id"]
_SAMPLE_FOLDER = {"albumartist": "U2", "title": "The Joshua Tree", "year": "1987", "container": "FLAC",
                  "bit_depth": 24, "sampling_rate": 96, "albumcomposer": "Unknown", "id": "1234567"}
_SAMPLE_TRACK = {"tracknumber": 3, "title": "Running to Stand Still", "artist": "U2", "albumartist": "U2",
                 "explicit": "", "composer": "Unknown", "albumcomposer": "Unknown", "id": "7654321"}


def naming_preview(folder_fmt: str, track_fmt: str, root: str) -> tuple[str | None, str | None]:
    """Return (preview path, error). Mirrors streamrip's formatting closely enough to catch mistakes."""
    try:
        folder = folder_fmt.format(**_SAMPLE_FOLDER)
    except (KeyError, IndexError, ValueError) as e:
        return None, f"Folder pattern: unknown or broken placeholder {e}"
    try:
        track = track_fmt.format(**_SAMPLE_TRACK)
    except (KeyError, IndexError, ValueError) as e:
        return None, f"File name pattern: unknown or broken placeholder {e}"
    if "/" in track or "\\" in track:
        return None, "File name pattern can't contain / or \\ (use the folder pattern for folders)."
    if not folder.strip(" /\\") or not track.strip():
        return None, "Patterns can't be empty."
    parts = [p.strip() for p in re.split(r"[\\/]", folder) if p.strip()]
    sep = "\\" if sys.platform.startswith("win") else "/"
    return sep.join([root.rstrip("\\/")] + parts + [track.strip() + ".flac"]), None



# ======================================================================================
# Download engine: every job runs in its own process (like running `rip` in a terminal),
# with per-track verification/retries, retry passes, re-checks and a watchdog.
# ======================================================================================
import multiprocessing as mp  # noqa: E402

STALL_SECONDS = 600       # no activity at all from a job for this long -> restart it
JOB_RESTARTS = 3          # process crash/stall restarts per job
TRACK_ATTEMPTS = 4        # attempts per track inside one pass
RETRY_PASSES = 3          # extra passes for tracks that still failed


class _ChildProgress:
    def __init__(self, send):
        self.send, self.n, self.titles = send, 0, []

    def get_callback(self, total: int, desc: str):
        self.n += 1
        tid = f"{os.getpid()}-{self.n}"
        title = self.titles[-1] if self.titles else ""
        st = {"done": 0, "total": max(int(total or 0), 1), "t0": time.time(), "last": 0.0}
        self.send("prog_start", tid, f"{title} — {desc}" if title else desc, st["total"])

        def _update(x: int):
            st["done"] += x
            now = time.time()
            if now - st["last"] > 0.25 or st["done"] >= st["total"]:
                st["last"] = now
                self.send("prog_update", tid, st["done"], st["total"],
                          st["done"] / max(now - st["t0"], 1e-3))

        return sr_progress.Handle(_update, lambda: self.send("prog_done", tid))

    def add_title(self, title):
        self.titles.append(title.strip())
        self.send("titles", list(self.titles))

    def remove_title(self, title):
        try:
            self.titles.remove(title.strip())
        except ValueError:
            pass
        self.send("titles", list(self.titles))

    def cleanup(self):
        pass


def _patch_media(OUT: dict, UNAV: set, ALBUM_OF: dict, send):
    """Track every track's outcome, and replace streamrip's single-retry download with a verified one."""
    from streamrip.media import track as trk
    from streamrip.media.semaphore import global_download_semaphore

    def wrap_resolve(orig, album_track: bool):
        async def resolve(self):
            tid = str(self.id)
            if OUT.get(tid, ("",))[0] in ("ok", "have"):
                return None  # finished in an earlier pass / process, or already in your library
            if self.db.downloaded(tid):
                OUT[tid] = ("skipped",)
                send("t_state", tid, "skipped")
                return None
            send("t_state", tid, "preparing")
            if album_track:
                try:
                    ALBUM_OF[tid] = str(self.album.info.id)
                except Exception:  # noqa: BLE001
                    pass
            try:
                r = await orig(self)
            except Exception as e:  # noqa: BLE001
                OUT[tid] = ("error", f"{e.__class__.__name__}: {e}", tid)
                send("t_state", tid, "error", f"{e.__class__.__name__}: {e}")
                return None
            if r is None:
                if tid in UNAV:
                    OUT[tid] = ("unavailable",)
                    send("t_state", tid, "unavailable")
                else:
                    OUT[tid] = ("error", "couldn't get track info", tid)
                    send("t_state", tid, "error", "couldn't get track info")
            else:
                OUT[tid] = ("pending",)
                send("t_state", tid, "queued", getattr(getattr(r, "meta", None), "title", ""))
            return r
        return resolve

    trk.PendingTrack.resolve = wrap_resolve(trk.PendingTrack.resolve, True)
    trk.PendingSingle.resolve = wrap_resolve(trk.PendingSingle.resolve, False)

    async def download(self):
        tid, title = str(self.meta.info.id), self.meta.title
        last = None
        async with global_download_semaphore(self.config.session.downloads):
            for attempt in range(TRACK_ATTEMPTS):
                try:
                    send("t_state", tid, "downloading" if attempt == 0 else f"retry {attempt}", title)
                    size = max(int(await self.downloadable.size() or 0), 1)
                    st = {"done": 0, "t0": time.time(), "last": 0.0}

                    def cb(x, st=st, size=size):
                        st["done"] += x
                        now = time.time()
                        if now - st["last"] > 0.3:
                            st["last"] = now
                            send("t_prog", tid, st["done"], size, st["done"] / max(now - st["t0"], 1e-3))

                    send("t_prog", tid, 0, size, 0.0)
                    await self.downloadable.download(self.download_path, cb)
                    send("t_prog", tid, size, size, 0.0)
                    if not os.path.isfile(self.download_path) or os.path.getsize(self.download_path) < 1024:
                        raise IOError("the file wasn't written")
                    return
                except Exception as e:  # noqa: BLE001
                    last = e
                    try:
                        os.remove(self.download_path)
                    except OSError:
                        pass
                    if attempt < TRACK_ATTEMPTS - 1:
                        wait = 3 * (attempt + 1)
                        send("log", "INFO", f"'{title}': {e.__class__.__name__} {e} — retrying in {wait}s")
                        await asyncio.sleep(wait)
        OUT[tid] = ("error", f"{last.__class__.__name__}: {last}", title)
        send("t_state", tid, "error", f"{last.__class__.__name__}: {last}")
        raise RuntimeError(f"Couldn't download '{title}': {last}")

    trk.Track.download = download

    orig_post = trk.Track.postprocess

    async def postprocess(self):
        tid = str(self.meta.info.id)
        send("t_state", tid, "saving")
        try:
            await orig_post(self)
        except Exception as e:  # noqa: BLE001
            OUT[tid] = ("error", f"saving/tagging failed: {e}", self.meta.title)
            send("t_state", tid, "error", f"saving/tagging failed: {e}")
            raise
        OUT[tid] = ("ok",)
        send("t_state", tid, "ok")
        send("track_ok", tid)

    trk.Track.postprocess = postprocess


def _child_entry(job: dict, opts: dict, q):
    def send(*a):
        try:
            q.put(a)
        except Exception:  # noqa: BLE001
            pass
    try:
        asyncio.run(_child_run(job, opts, send))
    except BaseException as e:  # noqa: BLE001
        send("fatal", f"{e.__class__.__name__}: {e}", traceback.format_exc())


async def _child_run(job: dict, opts: dict, send):
    import streamrip.console as sr_console
    sr_console.console.quiet = True

    OUT: dict = {t: ("ok",) for t in job.get("done_ids", [])}
    UNAV: set = set()
    ALBUM_OF: dict = {}

    class _H(logging.Handler):
        def emit(self, r):
            msg = r.getMessage()
            tid = unavail_id(msg)
            if tid:
                UNAV.add(tid)
                send("log", "NOTE", f"Track {tid} isn't streamable on Tidal right now — will re-check, "
                                    "then look for another version.")
            elif "Persistent error downloading" not in msg and "Error downloading track" not in msg:
                send("log", r.levelname, msg)

    lg = logging.getLogger("streamrip")
    lg.handlers = [_H()]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    sr_progress._p = _ChildProgress(send)
    _patch_media(OUT, UNAV, ALBUM_OF, send)

    if opts.get("main_artist_only", True):
        # streamrip joins every listed artist ("Ni'jah, Childish Gambino, KIRBY") into the album artist, which
        # ends up in folder names and the ALBUMARTIST tag. Use Tidal's main artist for the release instead.
        try:
            from streamrip.metadata import album as md_album

            for fname in ("from_tidal", "from_tidal_playlist_track_resp"):
                orig_fn = getattr(md_album.AlbumMetadata, fname, None)
                if orig_fn is None:
                    continue

                def _wrapped(cls, resp, _orig=orig_fn.__func__):
                    meta = _orig(cls, resp)
                    main = ((resp or {}).get("artist") or {}).get("name") if isinstance(resp, dict) else None
                    if meta is not None and main:
                        meta.albumartist = main
                    return meta

                setattr(md_album.AlbumMetadata, fname, classmethod(_wrapped))
        except Exception as e:  # noqa: BLE001  (never let this stop a download)
            send("log", "WARNING", f"Couldn't apply 'main artist only' naming: {e}")

    data = job.get("data") or {}
    have_songs = [x for x in (data.get("have") or []) if isinstance(x, str)]
    into = data.get("into") if isinstance(data.get("into"), str) else None
    if into and os.path.isdir(into) and job["media_type"] == "album":
        # "complete this album": the missing songs go into the folder the album is already in
        try:
            from streamrip.media import album as sr_album
            sr_album.PendingAlbum._album_folder = lambda self, parent, meta, _p=into: _p
            send("log", "INFO", f"Saving the missing songs into {into}")
        except Exception as e:  # noqa: BLE001
            send("log", "WARNING", f"Couldn't use the existing album folder: {e}")

    orig_gm = sr_tidal.TidalClient.get_metadata

    async def get_metadata(self, item_id, media_type):
        r = await orig_gm(self, item_id, media_type)
        if media_type == "album" and isinstance(r, dict):
            tracks = r.get("tracks", [])
            send("tracklist", str(item_id), r.get("title", ""), [
                (str(t.get("id")), t.get("volumeNumber") or 1, t.get("trackNumber") or 0,
                 t.get("title", "") + (f" ({t['version']})" if t.get("version") else ""))
                for t in tracks])
            if have_songs:
                left = list(have_songs)
                for t in tracks:
                    tid = str(t.get("id"))
                    hit = next((x for x in left if same_song(t.get("title", ""), x)), None)
                    if hit is not None and OUT.get(tid, ("",))[0] != "ok":
                        left.remove(hit)
                        OUT[tid] = ("have",)
                        send("t_state", tid, "have")
        return r

    sr_tidal.TidalClient.get_metadata = get_metadata

    config = Backend._load_config()
    s = config.session
    s.downloads.folder = opts["folder"]
    s.downloads.source_subdirectories = opts["source_subdirs"]
    s.tidal.quality = opts["quality"]
    s.database.downloads_enabled = opts["skip_history"]
    s.cli.progress_bars = True
    os.makedirs(opts["folder"], exist_ok=True)

    async def heartbeat():
        while True:
            await asyncio.sleep(15)
            send("hb")

    hb = asyncio.create_task(heartbeat())

    def persist_tokens():
        c, cf = config.session.tidal, config.file.tidal
        if c.access_token and c.access_token != cf.access_token:
            cf.access_token, cf.refresh_token = c.access_token, c.refresh_token
            cf.token_expiry, cf.user_id, cf.country_code = c.token_expiry, c.user_id, c.country_code
            config.file.set_modified()
            config.save_file()

    async def run_pass(items):
        for attempt in range(3):
            try:
                async with Main(config) as main:
                    for mtype, iid in items:
                        await main.add_by_id("tidal", mtype, iid)
                    await main.resolve()
                    if main.media:
                        await main.rip()
                persist_tokens()
                return
            except Exception as e:  # noqa: BLE001  (login/metadata failure for the whole pass)
                if attempt == 2:
                    raise
                send("log", "INFO", f"Tidal hiccup ({e.__class__.__name__}: {e}); "
                                    f"retrying in {5 * (attempt + 1)}s")
                await asyncio.sleep(5 * (attempt + 1))

    def ids(state):
        return [t for t, v in OUT.items() if v[0] == state]

    # 0) items found on Deezer: find the same release on Tidal first
    if str(job["item_id"]).startswith("dz:"):
        left = tidal_cooling_down()
        send("log", "INFO", f"Finding “{job.get('data', {}).get('title') or job.get('data', {}).get('name')}” on Tidal"
                            + (f" (waiting {left:.0f}s for Tidal's rate limit first)" if left else "") + "…")
        b = Backend(None)
        try:
            tid, how = await tidal_match(b, job["media_type"], job.get("data") or {})
        finally:
            if b.client is not None:
                try:
                    await b.client.session.close()
                except Exception:  # noqa: BLE001
                    pass
        if not tid:
            hb.cancel()
            send("done", {"ok": 0, "skipped": 0, "unavailable": 0, "swapped": 0, "recovered": 0,
                          "failed": [(job.get("data", {}).get("title", ""), "Couldn't find this release on Tidal")]})
            return
        send("log", "INFO", f"Matched on Tidal by {how} (Tidal id {tid}).")
        job["item_id"] = tid

    # 1) the job itself
    await run_pass([(job["media_type"], job["item_id"])])

    # 2) retry passes for tracks that failed (fresh links, fresh connections)
    recovered = 0
    for p in range(RETRY_PASSES):
        failed = ids("error")
        if not failed:
            break
        send("log", "INFO", f"Retrying {len(failed)} track(s) that didn't finish (pass {p + 2})…")
        for t in failed:
            send("t_state", t, "waiting_retry")
        await asyncio.sleep(4 * (p + 1))
        before = set(ids("ok"))
        for t in failed:
            OUT.pop(t, None)
        try:
            await run_pass([("track", t) for t in failed])
        except Exception as e:  # noqa: BLE001
            for t in failed:
                OUT.setdefault(t, ("error", str(e), t))
        for t in failed:  # a single that resolved to nothing and logged nothing is still a failure
            OUT.setdefault(t, ("error", "no response from Tidal", t))
        recovered += len(set(ids("ok")) - before)

    # 3) "not found" tracks: ask once more, then look for another version of the recording
    unav = ids("unavailable")
    if unav:
        await asyncio.sleep(3)
        before = set(ids("ok"))
        for t in unav:
            OUT.pop(t, None)
            UNAV.discard(t)
            send("t_state", t, "rechecking")
        try:
            await run_pass([("track", t) for t in unav])
        except Exception:  # noqa: BLE001
            pass
        for t in unav:
            OUT.setdefault(t, ("unavailable",))
            if OUT[t][0] == "error":  # failed differently on re-check; treat as unavailable
                OUT[t] = ("unavailable",)
        recovered += len(set(ids("ok")) - before)

    still = ids("unavailable")
    swapped = 0
    if still and not opts.get("find_alternates", True):
        for t in still:
            send("t_state", t, "unavailable_final")
    if still and opts.get("find_alternates", True):
        b = Backend(None)
        try:
            lookup = await b.lookup_tracks(job["media_type"], job["item_id"], job.get("data"), still, ALBUM_OF)
            alts = {}
            for t in still:
                tr = lookup.get(t)
                alt = await b.find_alternate(tr) if tr else None
                if alt:
                    alts[t] = str(alt["id"])
                    send("log", "INFO", f"Using another Tidal version of '{tr.get('title')}' (id {alt['id']})")
            for t in still:
                if t not in alts:
                    send("t_state", t, "unavailable_final")
            if alts:
                for orig, alt in alts.items():
                    send("t_alias", alt, orig)
                await run_pass([("track", a) for a in alts.values()])
                for orig, alt in alts.items():
                    if OUT.get(alt, ("",))[0] in ("ok", "skipped"):
                        OUT[orig] = ("swapped",)
                        OUT.pop(alt, None)
                        swapped += 1
                        send("t_state", orig, "swapped")
                    else:
                        send("t_state", orig, "unavailable_final")
        except Exception as e:  # noqa: BLE001
            send("log", "WARNING", f"Couldn't look for other versions: {e}")
            for t in still:
                send("t_state", t, "unavailable_final")
        finally:
            if b.client is not None:
                try:
                    await b.client.session.close()
                except Exception:  # noqa: BLE001
                    pass

    failed = [(v[2] if len(v) > 2 else t, v[1]) for t, v in OUT.items() if v[0] == "error"]
    for title, why in failed:
        send("log", "ERROR", f"Gave up on '{title}': {why}")
    hb.cancel()
    send("done", {
        "ok": len(ids("ok")), "skipped": len(ids("skipped")), "failed": failed, "have": len(ids("have")),
        "unavailable": len(ids("unavailable")), "swapped": swapped, "recovered": recovered,
    })


def summary_status(sm: dict) -> str:
    ok, skipped, failed, unav = sm["ok"], sm["skipped"], sm["failed"], sm["unavailable"]
    notes = []
    if sm.get("recovered"):
        notes.append(f"{sm['recovered']} recovered on retry")
    if sm.get("swapped"):
        notes.append(f"{sm['swapped']} swapped for another version")
    if unav:
        notes.append(f"{unav} not available on Tidal")
    if skipped:
        notes.append(f"{skipped} already downloaded")
    if sm.get("have"):
        notes.append(f"{sm['have']} already in your library")
    if ok == 0 and not sm.get("swapped"):
        if failed:
            return f"Failed: {failed[0][1]}"
        if unav and not skipped:
            return "Unavailable on Tidal in your region"
        if sm.get("have") and not skipped:
            return "Skipped (you already have every song)"
        return "Skipped (already downloaded)"
    head = f"Done with {len(failed)} error(s)" if failed else "Done"
    head += f" — {ok + sm.get('swapped', 0)} track(s)"
    return head + (", " + ", ".join(notes) if notes else "")


class DownloadManager:
    """Runs queued jobs one at a time, each in a fresh process, and relays its events to the UI."""

    def __init__(self, ui: "UiBridge", paused: bool = False):
        import collections
        self.ui = ui
        self._items: "collections.deque" = collections.deque()
        self._cv = threading.Condition()
        self.paused = paused
        self._pausing = False
        self.proc = None
        self.current: DownloadJob | None = None
        self._cancel = False
        self.stopping = False
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, job: DownloadJob, opts: dict, front: bool = False):
        with self._cv:
            (self._items.appendleft if front else self._items.append)((job, opts))
            self._cv.notify_all()

    def waiting(self) -> int:
        with self._cv:
            return sum(1 for j, _ in self._items if j.status != "Removed")

    def pause(self):
        """Stop after putting the current download back at the front of the queue (finished songs are kept)."""
        with self._cv:
            self.paused = True
            busy = self.current is not None
            if busy:
                self._pausing = True
        if busy:
            self.cancel_current()

    def resume(self):
        with self._cv:
            self.paused = False
            self._cv.notify_all()

    def cancel_current(self):
        self._cancel = True
        p = self.proc
        if p is not None and p.is_alive():
            p.terminate()

    def shutdown(self):
        self.stopping = True
        self.cancel_current()

    def _loop(self):
        ctx = mp.get_context("spawn")
        while True:
            with self._cv:
                while self.paused or not self._items:
                    self._cv.wait()
                job, opts = self._items.popleft()
                if job.status == "Removed":
                    continue
                self.current, self._cancel, self._pausing = job, False, False
            try:
                self._run_job(ctx, job, opts)
            except Exception as e:  # noqa: BLE001  (never let the queue thread die)
                _LOG_QUEUE.put(f"[ERROR] Download manager: {e}")
                self.ui.post("job_status", job.row, f"Failed: {e}")
            finally:
                self.current, self.proc = None, None

    def _run_job(self, ctx, job: DownloadJob, opts: dict):
        self.current = job
        self.ui.post("job_status", job.row, "Downloading…")
        done_ids: set = set(job.done_ids)
        summary = None
        last_err = None
        for attempt in range(JOB_RESTARTS + 1):
            q = ctx.Queue()
            payload = {"media_type": job.media_type, "item_id": job.item_id, "data": job.data,
                       "done_ids": sorted(done_ids)}
            if self._cancel:
                break
            p = ctx.Process(target=_child_entry, args=(payload, opts, q), daemon=True)
            self.proc = p
            p.start()
            if self._cancel:  # stopped/paused while it was starting
                p.terminate()
            last = time.time()
            while True:
                try:
                    msg = q.get(timeout=1)
                except queue.Empty:
                    if not p.is_alive():
                        last_err = last_err or f"download process exited (code {p.exitcode})"
                        break
                    if time.time() - last > STALL_SECONDS:
                        last_err = "download stalled"
                        _LOG_QUEUE.put("[WARNING] Download stalled; restarting it…")
                        p.terminate()
                        break
                    continue
                except Exception as e:  # noqa: BLE001  (queue broken by a killed process)
                    last_err = str(e)
                    break
                last = time.time()
                kind = msg[0]
                if kind == "log":
                    _LOG_QUEUE.put(f"[{msg[1]}] {msg[2]}")
                elif kind == "track_ok":
                    done_ids.add(msg[1])
                    if msg[1] not in job.done_ids:
                        job.done_ids.append(msg[1])
                    self.ui.post("jobevt", job.row, "t_state", (msg[1], "ok"))
                elif kind == "hb":
                    pass
                elif kind == "done":
                    summary = msg[1]
                    break
                elif kind == "fatal":
                    last_err = msg[1]
                    _LOG_QUEUE.put(f"[ERROR] {msg[1]}")
                    break
                elif kind in ("tracklist", "t_state", "t_prog", "t_alias"):
                    self.ui.post("jobevt", job.row, kind, msg[1:])
                else:
                    self.ui.post(kind, *msg[1:])
            p.join(5)
            if p.is_alive():
                p.terminate()
            self.proc = None
            self.ui.post("prog_clear")
            if summary or self._cancel:
                break
            if attempt < JOB_RESTARTS:
                _LOG_QUEUE.put(f"[INFO] Restarting this download ({attempt + 1}/{JOB_RESTARTS}); "
                               f"{len(done_ids)} finished track(s) will be kept.")
                time.sleep(3 * (attempt + 1))
        if self._cancel and self.stopping:
            return  # app shutting down: leave the job as it was so it resumes on the next start
        if self._cancel and self._pausing:
            self._pausing = False
            self.ui.post("job_status", job.row, "Queued")
            self.submit(job, opts, front=True)
            return
        if self._cancel:
            status = "Cancelled"
        elif summary:
            status = summary_status(summary)
        else:
            status = f"Failed: {last_err}"
        self.ui.post("job_status", job.row, status)


def friendly_error(e: Exception) -> str:
    """Turn exceptions into plain-English messages."""
    status = getattr(e, "status", None)
    text = str(e) or e.__class__.__name__
    if status in (401, 403) or "Refresh failed" in text or "Access token" in text:
        return "Your Tidal session has expired. Click 'Log in to Tidal' to sign in again."
    if status == 429:
        return "Tidal is rate-limiting requests. Wait a minute and try again."
    if is_transient(e):
        return "Lost the connection to Tidal (it retried a few times). Check your internet and try again."
    if isinstance(e, NonStreamableError):
        return "That item isn't available on Tidal in your region."
    if "Not logged in" in text:
        return text
    return text


# ======================================================================================
# Deezer catalog (public, no account) - a second source for search / artist / album data,
# used when Tidal is rate-limiting. Items are converted to the same shape Tidal uses,
# with ids prefixed "dz:" so the downloader knows to find them on Tidal first.
# ======================================================================================
DEEZER_API = os.environ.get("TIDERIP_DEEZER_API", "https://api.deezer.com").rstrip("/")


def fans_to_popularity(fans) -> int:
    """Deezer has fan counts, Tidal has a 0-100 popularity. Map fans onto roughly the same scale."""
    import math
    try:
        f = float(fans or 0)
    except (TypeError, ValueError):
        return 0
    return int(max(0, min(100, round(15 * math.log10(f + 1)))))  # 100 fans ~30, 10k ~60, 1M ~90


class Deezer:
    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Semaphore(6)
        self._times: list = []
        self._cache: dict = {}

    async def _get(self, path: str, params: dict | None = None) -> dict:
        key = (path, tuple(sorted((params or {}).items())))
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < 1800:
            return hit[1]
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        async with self._lock:
            now = time.time()  # Deezer allows 50 requests / 5 s; stay well under it
            self._times = [t for t in self._times if now - t < 5]
            if len(self._times) >= 45:
                await asyncio.sleep(5 - (now - self._times[0]))
            self._times.append(time.time())
            for attempt in range(3):
                try:
                    async with self._session.get(f"{DEEZER_API}{path}", params=params or {}) as r:
                        data = await r.json(content_type=None)
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if attempt == 2:
                        raise RuntimeError("Deezer isn't answering either. Check the server's internet connection.")
                    await asyncio.sleep(1 + attempt)
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            if err.get("code") == 4:  # quota
                await asyncio.sleep(5)
                return await self._get(path, params)
            raise RuntimeError(f"Deezer: {err.get('message', 'error')}")
        self._cache[key] = (time.time(), data)
        return data

    # ---- converters: Deezer -> Tidal-shaped dicts
    @staticmethod
    def _type(rt: str | None) -> str:
        return {"single": "SINGLE", "ep": "EP", "compile": "COMPILATION"}.get((rt or "album").lower(), "ALBUM")

    @classmethod
    def artist(cls, a: dict) -> dict:
        return {"id": f"dz:{a.get('id')}", "name": a.get("name", ""), "picture": a.get("picture_big") or a.get("picture_medium"),
                "source": "deezer", "fans": a.get("nb_fan"), "popularity": fans_to_popularity(a.get("nb_fan"))}

    @classmethod
    def album(cls, a: dict, artist: dict | None = None) -> dict:
        art = a.get("artist") or artist or {}
        return {"id": f"dz:{a.get('id')}", "title": a.get("title", ""), "type": cls._type(a.get("record_type")),
                "releaseDate": a.get("release_date") or "", "cover": a.get("cover_big") or a.get("cover_medium"),
                "artist": {"id": f"dz:{art.get('id')}", "name": art.get("name", "")},
                "numberOfTracks": a.get("nb_tracks"), "duration": a.get("duration"),
                "explicit": bool(a.get("explicit_lyrics")), "upc": a.get("upc"), "source": "deezer",
                "popularity": fans_to_popularity(a.get("fans")), "genre_id": a.get("genre_id")}

    @classmethod
    def track(cls, t: dict, album: dict | None = None, index: int = 0) -> dict:
        alb = t.get("album") or album or {}
        art = t.get("artist") or {}
        return {"id": f"dz:{t.get('id')}", "title": t.get("title_short") or t.get("title", ""),
                "version": t.get("title_version") or None, "duration": t.get("duration"),
                "trackNumber": t.get("track_position") or index + 1, "volumeNumber": t.get("disk_number") or 1,
                "explicit": bool(t.get("explicit_lyrics")), "isrc": t.get("isrc"),
                "artist": {"id": f"dz:{art.get('id')}", "name": art.get("name", "")},
                "album": {"id": f"dz:{alb.get('id')}", "title": alb.get("title", ""),
                          "cover": alb.get("cover_big") or alb.get("cover_medium")},
                "source": "deezer"}

    # ---- queries
    async def search(self, q: str) -> dict:
        res = await asyncio.gather(self._get("/search/artist", {"q": q, "limit": 12}),
                                   self._get("/search/album", {"q": q, "limit": 30}),
                                   self._get("/search/track", {"q": q, "limit": 30}))
        return {"artists": [self.artist(a) for a in res[0].get("data", [])],
                "albums": [self.album(a) for a in res[1].get("data", [])],
                "tracks": [self.track(t) for t in res[2].get("data", [])]}

    async def get_artist(self, dz_id: str) -> dict:
        i = str(dz_id).removeprefix("dz:")
        a, albums = await asyncio.gather(self._get(f"/artist/{i}"), self._get(f"/artist/{i}/albums", {"limit": 300}))
        out = self.artist(a)
        out["albums"] = [self.album(x, a) for x in albums.get("data", [])]
        return out

    async def get_album(self, dz_id: str) -> dict:
        i = str(dz_id).removeprefix("dz:")
        a, tr = await asyncio.gather(self._get(f"/album/{i}"), self._get(f"/album/{i}/tracks", {"limit": 500}))
        out = self.album(a)
        out["tracks"] = [self.track(t, a, n) for n, t in enumerate(tr.get("data", []))]
        out["numberOfTracks"] = out["numberOfTracks"] or len(out["tracks"])
        return out

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()


# Deezer's genre names, shortened for filter chips
_GENRE_SHORT = {"Rap/Hip Hop": "Hip-hop", "Films/Games": "Soundtracks", "Latin Music": "Latin", "Soul & Funk": "Soul & Funk",
                "Electro": "Electronic", "Dance": "Dance", "Alternative": "Alternative", "R&B": "R&B",
                "Asian Music": "Asian", "African Music": "African", "Brazilian Music": "Brazilian",
                "Indian Music": "Indian", "Kids": "Kids", "Folk": "Folk"}


async def add_genres(dz: "Deezer", items: list, progress=None, budget: float = 150.0) -> int:
    """Give each suggestion {"album": {...}} a "genre", from Deezer's catalogue (the album's own genre, or the
    artist's usual one). Cached for 30 days in genres.json. Returns how many got one."""
    path = os.path.join(APP_DIR, "genres.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:  # noqa: BLE001
        cache = {}
    names = cache.setdefault("names", {})
    arts = cache.setdefault("artists", {})
    t_end = time.time() + budget
    if not names:
        try:
            d = await dz._get("/genre")
            for g in d.get("data", []):
                if g.get("id"):
                    names[str(g["id"])] = _GENRE_SHORT.get(g.get("name", ""), g.get("name", ""))
        except Exception:  # noqa: BLE001
            pass

    async def artist_info(album: dict) -> dict | None:
        name = (album.get("artist") or {}).get("name") or item_artist(album)
        k = norm(name)
        hit = arts.get(k)
        if hit and time.time() - hit.get("t", 0) < 30 * 86400:
            return hit
        if time.time() > t_end:
            return None
        try:
            aid = str((album.get("artist") or {}).get("id") or "")
            if not aid.startswith("dz:"):
                d = await dz._get("/search/artist", {"q": name, "limit": 10})
                raw = next((a for a in d.get("data", []) if norm(a.get("name")) == k), None)
                aid = f"dz:{raw['id']}" if raw else ""
            info = {"t": time.time(), "main": None, "albums": {}}
            if aid:
                d = await dz._get(f"/artist/{aid[3:]}/albums", {"limit": 300})
                counts: Counter = Counter()
                for a in d.get("data", []):
                    g = a.get("genre_id")
                    if g and int(g) > 0:
                        info["albums"][norm(a.get("title"))] = str(g)
                        counts[str(g)] += 1
                info["main"] = counts.most_common(1)[0][0] if counts else None
        except Exception:  # noqa: BLE001
            return None
        arts[k] = info
        return info

    sem = asyncio.Semaphore(4)
    done = got = 0
    by_artist: dict = defaultdict(list)
    for it in items:
        a = it.get("album") or {}
        by_artist[norm((a.get("artist") or {}).get("name") or item_artist(a))].append(it)

    async def one(group):
        nonlocal done, got
        async with sem:
            a0 = group[0]["album"]
            info = await artist_info(a0)
        for it in group:
            a = it["album"]
            g = str(a.get("genre_id") or "") if a.get("genre_id") and int(a.get("genre_id") or 0) > 0 else None
            if not g and info:
                g = info["albums"].get(norm(a.get("title"))) or info.get("main")
            it["genre"] = names.get(g) if g else None
            got += bool(it["genre"])
        done += 1
        if progress and done % 10 == 0:
            progress(f"Sorting suggestions by genre… {done}/{len(by_artist)} artists", 100)

    await asyncio.gather(*(one(g) for g in by_artist.values()))
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, path)
    except OSError:
        pass
    return got


def tidal_cooling_down() -> float:
    """Seconds left on Tidal's shared rate-limit pause (0 if none)."""
    return max(0.0, _cooldown_until() - time.time())


async def tidal_match(backend: "Backend", media_type: str, data: dict) -> tuple[str | None, str]:
    """Find the Tidal release for a Deezer item. Returns (tidal id or None, how it matched)."""
    title, artist = data.get("title") or data.get("name") or "", item_artist(data)
    if media_type == "artist":
        for it in (await backend.search("artist", data.get("name", ""))):
            if norm(it.get("name")) == norm(data.get("name")):
                return str(it["id"]), "artist name"
        return None, ""
    kind = "album" if media_type == "album" else "track"
    queries = [f"{artist} {title}", title]
    best, best_score, how = None, 0, ""
    for q in queries:
        for c in await backend.search(kind, q):
            score, why = 0, ""
            if kind == "album" and data.get("upc") and str(c.get("upc") or "").lstrip("0") == str(data["upc"]).lstrip("0"):
                score, why = 100, "barcode (UPC)"
            elif kind == "track" and data.get("isrc") and c.get("isrc") == data["isrc"]:
                score, why = 100, "recording code (ISRC)"
            elif norm(c.get("title")) == norm(title) and (norm(item_artist(c)).startswith(norm(artist)[:8]) or
                                                          norm(artist).startswith(norm(item_artist(c))[:8])):
                score, why = 60, "title and artist"
                if kind == "album" and data.get("numberOfTracks") and c.get("numberOfTracks") == data["numberOfTracks"]:
                    score += 15
                if kind == "track" and abs((c.get("duration") or 0) - (data.get("duration") or 0)) <= 3:
                    score += 15
                if bool(c.get("explicit")) == bool(data.get("explicit")):
                    score += 5
            if score > best_score:
                best, best_score, how = c, score, why
        if best_score >= 100:
            break
    return (str(best["id"]), how) if best and best_score >= 60 else (None, "")


# ======================================================================================
# Catalog: artist / similar-artist / album lookups for For you, New & Hot and Fill the gaps.
# Uses Tidal while it's available and switches to Deezer whenever Tidal is rate-limiting
# (or slow), so those pages keep working. Deezer items carry "dz:" ids and are matched to
# Tidal when they download.
# ======================================================================================
_FAIL = object()
_MISS = object()
_RELEASE_KEYS = ("id", "title", "type", "releaseDate", "streamStartDate", "cover", "numberOfTracks", "popularity",
                 "explicit", "audioQuality", "artist", "artists", "version", "upc", "source", "genre_id", "duration")


class _CatalogCache:
    """What Tidal/Deezer told us about artists, discographies and similar artists, kept on disk so the
    second look at anything is instant. Shared by For you, New & Hot, Fill the gaps and the background refresh."""
    TTL = {"artist": 60 * 86400, "none": 7 * 86400, "albums": 3 * 86400, "similar": 14 * 86400, "radio": 3 * 86400}

    def __init__(self):
        self.d: dict | None = None
        self.dirty = False
        self.saved = 0.0
        self.lock = threading.Lock()

    @property
    def path(self):
        return os.path.join(APP_DIR, "catalog_cache.json")

    def _load(self):
        if self.d is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    raw = json.load(f)
                old = time.time() - 61 * 86400
                self.d = {k: v for k, v in raw.items() if isinstance(v, list) and len(v) == 2 and v[0] > old}
            except Exception:  # noqa: BLE001
                self.d = {}

    def get(self, key: str, kind: str):
        self._load()
        e = self.d.get(key)
        if e is None:
            return _MISS
        ttl = self.TTL["none"] if e[1] is None and kind == "artist" else self.TTL[kind]
        return e[1] if time.time() - e[0] < ttl else _MISS

    def put(self, key: str, val):
        self._load()
        self.d[key] = [time.time(), val]
        self.dirty = True

    def age(self, key: str) -> float | None:
        self._load()
        e = self.d.get(key)
        return time.time() - e[0] if e else None

    def save(self, force: bool = False):
        if not self.dirty or self.d is None or (not force and time.time() - self.saved < 30):
            return
        with self.lock:
            snap = dict(self.d)
            self.dirty, self.saved = False, time.time()
            try:
                os.makedirs(APP_DIR, exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(snap, f, separators=(",", ":"))
                os.replace(tmp, self.path)
            except OSError:
                self.dirty = True

    def clear(self):
        self.d = {}
        self.dirty = True


CATALOG_CACHE = _CatalogCache()


class Catalog:
    """Tidal and Deezer side by side. Tidal only allows about one request a second, so when Tidal is already
    busy (or rate-limiting) the next lookup goes to Deezer (about 8 a second) instead of waiting in line.
    Answers are cached on disk (CATALOG_CACHE)."""

    _tidal_inflight = 0  # shared by every Catalog in this process

    def __init__(self, backend: "Backend", deezer: Deezer | None = None, tidal_slots: int = 2, fresh: bool = False):
        self.b = backend
        self.dz = deezer or Deezer()
        self._own_dz = deezer is None
        self.used: set = set()
        self.tidal_slots = tidal_slots
        self.fresh = fresh       # ignore the cache (re-check everything)
        self.cache_hits = 0
        self.cache = CATALOG_CACHE

    async def close(self):
        await asyncio.to_thread(self.cache.save, True)
        if self._own_dz:
            await self.dz.close()

    def _get(self, key, kind):
        if self.fresh:
            return _MISS
        v = self.cache.get(key, kind)
        if v is not _MISS:
            self.cache_hits += 1
        return v

    def tidal_free(self) -> bool:
        return (self.tidal_slots > 0 and tidal_cooling_down() <= 0 and self.b.has_creds()
                and Catalog._tidal_inflight < self.tidal_slots)

    async def _tidal(self, fn, timeout: float = 25.0, force: bool = False):
        if tidal_cooling_down() > 0 or not self.b.has_creds():
            return _FAIL
        if not force and not self.tidal_free():
            return _FAIL
        Catalog._tidal_inflight += 1
        try:
            r = await asyncio.wait_for(fn(), timeout)
        except Exception:  # noqa: BLE001  (429 turned into a timeout, network trouble, ...)
            return _FAIL
        finally:
            Catalog._tidal_inflight -= 1
        self.used.add("tidal")
        return r

    async def _deezer_artist(self, name: str) -> dict | None:
        k = norm(name)
        hit = self._get(f"artist:d:{k}", "artist")
        if hit is not _MISS:
            return hit
        try:
            d = await self.dz._get("/search/artist", {"q": name, "limit": 10})
            raw = next((a for a in d.get("data", []) if norm(a.get("name")) == k), None)
            hit = Deezer.artist(raw) if raw else None
        except Exception:  # noqa: BLE001
            return None  # not cached: try again next time
        self.cache.put(f"artist:d:{k}", hit)
        return hit

    async def _tidal_artist(self, name: str, force: bool = False):
        k = norm(name)
        hit = self._get(f"artist:t:{k}", "artist")
        if hit is not _MISS:
            return hit
        r = await self._tidal(lambda: self.b.search("artist", name), force=force)
        if r is _FAIL:
            return _FAIL
        hit = next((it for it in r[:10] if norm(it.get("name")) == k), None)
        if hit:
            hit = {x: hit.get(x) for x in ("id", "name", "picture", "popularity")}
        self.cache.put(f"artist:t:{k}", hit)
        return hit

    async def find_artist(self, name: str) -> dict | None:
        """Exact (normalised) name match only - a wrong match poisons everything downstream."""
        for candidate in dict.fromkeys([name, re.split(r",|;| feat\.? | ft\.? ", name, flags=re.I)[0].strip()]):
            if not candidate:
                continue
            k = norm(candidate)
            cached_t = self._get(f"artist:t:{k}", "artist")
            if cached_t is not _MISS and cached_t:
                return cached_t
            cached_d = self._get(f"artist:d:{k}", "artist")
            if cached_d is not _MISS and cached_d:
                self.used.add("deezer")
                return cached_d
            if cached_t is None and cached_d is None:
                continue  # neither has it (checked recently)
            hit = _FAIL
            if cached_t is _MISS and self.tidal_free():
                hit = await self._tidal_artist(candidate)
            if hit is _FAIL or hit is None:
                d = await self._deezer_artist(candidate)
                if d:
                    self.used.add("deezer")
                    return d
                if hit is _FAIL and cached_t is _MISS:  # Deezer doesn't know them: ask Tidal even if it's busy
                    hit = await self._tidal_artist(candidate, force=True)
            if hit and hit is not _FAIL:
                return hit
        return None

    async def _as_deezer(self, artist: dict) -> dict | None:
        if str(artist.get("id", "")).startswith("dz:"):
            return artist
        self.used.add("deezer")
        return await self._deezer_artist(artist.get("name", ""))

    async def similar(self, artist: dict) -> list[dict]:
        aid = str(artist.get("id", ""))
        hit = self._get(f"similar:{aid}", "similar")
        if hit is not _MISS:
            return hit
        if not aid.startswith("dz:"):
            r = await self._tidal(lambda: self.b.api(f"artists/{artist['id']}/similar"))
            if r is not _FAIL:
                out = [{x: a.get(x) for x in ("id", "name", "picture", "popularity")} for a in r.get("items", [])]
                self.cache.put(f"similar:{aid}", out)
                return out
        dz = await self._as_deezer(artist)
        if not dz:
            return []
        key = f"similar:{dz['id']}"
        hit = self._get(key, "similar")
        if hit is not _MISS:
            return hit
        try:
            d = await self.dz._get(f"/artist/{str(dz['id'])[3:]}/related", {"limit": 25})
            out = [Deezer.artist(a) for a in d.get("data", [])]
        except Exception:  # noqa: BLE001
            return []
        self.cache.put(key, out)
        return out

    async def albums(self, artist: dict, eps: bool) -> list[dict]:
        aid = str(artist.get("id", ""))
        hit = self._get(f"albums:{aid}:{int(eps)}", "albums")
        if hit is not _MISS:
            return hit
        if not aid.startswith("dz:"):
            async def tidal():
                out = (await self.b.api(f"artists/{artist['id']}/albums", {"limit": 100})).get("items", [])
                if eps:
                    out += (await self.b.api(f"artists/{artist['id']}/albums",
                                             {"filter": "EPSANDSINGLES", "limit": 100})).get("items", [])
                return out
            r = await self._tidal(tidal, timeout=40)
            if r is not _FAIL:
                out = [{k: x.get(k) for k in _RELEASE_KEYS if k in x} for x in r]
                self.cache.put(f"albums:{aid}:{int(eps)}", out)
                return out
        dz = await self._as_deezer(artist)
        if not dz:
            return []
        key = f"albums:{dz['id']}:{int(eps)}"
        hit = self._get(key, "albums")
        if hit is not _MISS:
            return hit
        try:
            num = str(dz["id"])[3:]
            d = await self.dz._get(f"/artist/{num}/albums", {"limit": 300})
            out = [Deezer.album(a, {"id": num, "name": dz.get("name", "")}) for a in d.get("data", [])]
        except Exception:  # noqa: BLE001
            return []
        out = [a for a in out if (a["type"] == "ALBUM" or (eps and a["type"] in ("EP", "SINGLE")))]
        self.cache.put(key, out)
        return out

    async def track_radio(self, song: dict) -> list[dict]:
        """Songs like this one: Tidal's track radio, or (while Tidal is busy or rate-limiting) Deezer's radio for
        the song's artist. Returns Tidal-shaped track dicts (each has an artist and an album)."""
        title, artist = song.get("title", ""), song.get("artist", "")
        key = f"radio:{norm(artist)}|{norm(title)}"
        hit = self._get(key, "radio")
        if hit is not _MISS:
            return hit
        q = f"{artist} {title}"

        def slim(items):
            return [{"artist": x.get("artist"), "artists": x.get("artists")} for x in items]

        async def tidal():
            items = await self.b.search("track", q)
            hit = next((x for x in items[:10] if norm(x.get("title")) == norm(title)
                        and norm(item_artist(x)).startswith(norm(artist)[:6])), None)
            if not hit:
                return []
            return (await self.b.api(f"tracks/{hit['id']}/radio", {"limit": 50})).get("items", [])

        r = await self._tidal(tidal)
        if r is not _FAIL and r:
            self.cache.put(key, slim(r))
            return r
        try:
            d = await self.dz._get("/search/track", {"q": q, "limit": 5})
            data = d.get("data", [])
            hit = next((x for x in data if norm(x.get("title_short") or x.get("title")) == norm(title)), None) \
                or (data[0] if data else None)
            if not hit or not (hit.get("artist") or {}).get("id"):
                return []
            self.used.add("deezer")
            rd = await self.dz._get(f"/artist/{hit['artist']['id']}/radio", {"limit": 50})
            out = [Deezer.track(x) for x in rd.get("data", [])]
        except Exception:  # noqa: BLE001
            return []
        self.cache.put(key, slim(out))
        return out

    def source_note(self) -> str:
        if "deezer" in self.used and "tidal" in self.used:
            return " (Tidal and Deezer shared the work, so it went faster)"
        if "deezer" in self.used:
            return " (from Deezer's catalogue — downloads still come from Tidal)"
        return ""


# ======================================================================================
# "Do I already have this?" - library ownership that survives renamed artists ("Kanye West" is
# "Ye" in Plex), collaborations ("Watch the Throne" under JAY-Z) and side projects ("¥$").
# ======================================================================================
_GENERIC_TITLES = None
_SEQUEL_TAIL = re.compile(r"^(\d+|ii|iii|iv|v|vi|pt\d*|part\d*|vol\d*|volume\d*|chapter\d*|act\d*)$")


def _generic_titles() -> set:
    global _GENERIC_TITLES
    if _GENERIC_TITLES is None:
        _GENERIC_TITLES = {norm(x) for x in (
            "Greatest Hits", "Best Of", "The Best Of", "Live", "Unplugged", "Remixes", "Untitled", "Collection",
            "The Collection", "Anthology", "Essentials", "The Essential", "Demos", "Singles", "Hits", "Unknown Album",
            "Self Titled", "Instrumentals", "Acoustic", "Christmas", "EP", "Mixtape", "Deluxe", "Love", "Home",
            "Intro", "Gold", "Platinum", "Classics", "Number Ones", "Icon", "Rarities", "B-Sides")}
    return _GENERIC_TITLES


def same_title(a: str, b: str) -> bool:
    """Normalised album titles that name the same album. Allows edition suffixes, but 'Donda' is not 'Donda 2'."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) <= 5 or not long_.startswith(short):
        return False
    return not _SEQUEL_TAIL.match(long_[len(short):])


class OwnedIndex:
    """Built once per library read. owned_ids() says which releases of an artist you already have."""

    def __init__(self, library: dict):
        self.titles_of: dict = defaultdict(set)   # normalised library artist -> normalised album titles
        self.by_title: dict = defaultdict(set)    # normalised album title -> normalised library artists
        for artist, titles in library.items():
            na = norm(artist)
            for t in titles:
                if t:
                    self.titles_of[na].add(t)
                    self.by_title[t].add(na)
        self._all_titles = list(self.by_title)

    def _artists_with(self, n: str) -> set:
        out = set(self.by_title.get(n, ()))
        if len(n) > 5:
            for t in self._all_titles:
                if t != n and same_title(n, t):
                    out |= self.by_title[t]
        return out

    def artist_titles(self, artist_name: str, release_titles: list | None = None) -> set:
        """Titles you own by this artist: same name, a looser name match, or an alias - a library artist that
        holds two or more of this artist's releases (e.g. "Ye" for "Kanye West")."""
        an = norm(artist_name)
        mine: set = set()
        for la, ts in self.titles_of.items():
            if la == an or (len(an) > 3 and len(la) > 3 and (an in la or la in an)):
                mine |= ts
        if release_titles:
            counts: Counter = Counter()
            for t in {norm(x) for x in release_titles if x}:
                if t:
                    for la in self._artists_with(t):
                        counts[la] += 1
            for la, c in counts.items():
                if c >= 2:
                    mine |= self.titles_of[la]
        return mine

    def owned_ids(self, artist_name: str, releases: list) -> set:
        mine = self.artist_titles(artist_name, [r.get("title") for r in releases])
        generic = _generic_titles()
        out = set()
        for r in releases:
            n = norm(r.get("title"))
            if not n:
                continue
            if any(same_title(n, o) for o in mine):
                out.add(str(r.get("id")))
                continue
            # filed under another artist in your library: a collaboration / side project / alias
            holders = self._artists_with(n)
            if not holders:
                continue
            credited = {norm((r.get("artist") or {}).get("name"))} | {norm(a.get("name")) for a in (r.get("artists") or [])}
            credited.discard("")
            exact = n in self.by_title  # the very same title (not just a prefix) is in your library
            if holders & credited or (n not in generic and (len(n) >= 8 or (exact and len(n) >= 4))):
                out.add(str(r.get("id")))
        return out


def drop_owned(index: "OwnedIndex", items: list[dict]) -> list[dict]:
    """Re-check saved suggestions against the library *now*. Items are {"album": {...}, "disco": [titles]}.
    Each artist is judged against their whole discography, so renamed artists are still recognised."""
    if index is None or not items:
        return items
    groups: dict = defaultdict(list)
    for it in items:
        groups[norm(item_artist(it.get("album") or {}))].append(it)
    keep_ids: set = set()
    for _, group in groups.items():
        name = item_artist(group[0]["album"])
        titles = {t for it in group for t in (it.get("disco") or [])}
        releases = [{"id": f"d{n}", "title": t} for n, t in enumerate(sorted(titles))]
        releases += [it["album"] for it in group]
        owned = index.owned_ids(name, releases)
        for it in group:
            if str(it["album"].get("id")) not in owned:
                keep_ids.add(id(it))
    return [it for it in items if id(it) in keep_ids]
