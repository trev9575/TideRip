<p align="center"><img src="unraid/tiderip.png" width="96" alt=""></p>

# TideRip

Search, browse and download music from **Tidal** in your browser. TideRip is a self-hosted web app for Unraid /
Docker, built on [streamrip](https://github.com/nathom/streamrip).

> **Installing on Unraid?** Follow the step-by-step guide: **[docs/INSTALL-UNRAID.md](docs/INSTALL-UNRAID.md)**

## Features

- **Search and browse:** artists, albums and songs, with big artist and album pages and cover grids. Artist pages
  show their **Popular** songs (marked when they're already in your library) and similar artists. Hover and press
  ⬇ to download, or Ctrl/Shift-click to pick several.
- **Keeps working when Tidal is busy.** If Tidal is rate-limiting (HTTP 429) or not answering, search and album
  pages switch to **Deezer's** public catalog automatically. Anything you queue is matched back to the exact Tidal
  release (by barcode/ISRC, then title, artist and length) and downloads when Tidal is ready.
- **Reliable downloads.** Each queued item runs in its own process, the same way the `rip` CLI does. Every song gets
  up to 4 attempts with backoff, files are checked before tagging, and failed songs get extra retry passes. There's a
  watchdog for crashes and stalls, Tidal's rate limits are handled automatically, and region-locked songs are swapped
  for another version of the same recording.
- **Per-song progress** on the Downloads page, plus a "now downloading" bar at the bottom.
- **Pause and resume** the whole queue. The current album goes back to the front of the queue with its finished
  songs kept, and the pause is remembered if the container restarts.
- **For you:** album suggestions from artists similar to the ones in your library. They're ranked so every part of
  your taste is represented, and weighted by what you actually **play** in Plex. **New & Hot** lists recent releases
  from your artists and similar ones. Filter by **genre** and **decade**.
- **Fill the gaps:** finds the albums by your artists that you don't have yet, with one click to download them.
  Tidal and Deezer share the lookups (Tidal only allows about one request a second) and everything is cached, so a
  first check of ~1,000 artists takes minutes and re-checks take seconds. It re-checks itself once a day in the
  background, and For you refreshes itself every few days, so both are ready when you open them.
  - **Incomplete albums:** albums you only have some songs of ("7 of 12"). Only the missing songs download, into
    the album's existing folder when TideRip can find it.
  - **Duplicates:** albums that are in your library more than once, with track counts, formats, folders and
    "Open in Plex" links. It's a report only; TideRip never deletes anything.
- **Health page:** Tidal sign-in and rate limit, VPN, Deezer, your library, free disk space, the queue and recent
  errors at a glance.
- **Plex, read-only:** reads your library and play counts. It never changes anything on Plex.
- **File naming** presets, including Plex/Jellyfin `Artist/Album (Year)/01 - Title`, with a live preview.

## Local network only

TideRip is meant to be reachable from your home network and over WireGuard, and nowhere else:

- Every request is checked against private address ranges: your LAN and Unraid's WireGuard tunnel (`10.253.x.x`).
  Connections from the internet are refused, even if a port is forwarded by mistake.
- Requests forwarded by a reverse proxy on behalf of an internet client are refused too.
- Pages must be opened by IP address or a local hostname (`tower`, `*.local`), which blocks DNS-rebinding tricks.
  Cross-site requests are refused.
- Optional extra password (`TIDERIP_PASSWORD`).

Don't forward port 8686 on your router. Use WireGuard to reach it from outside (see the install guide).

## Configuration

| Variable | Default | What it does |
|---|---|---|
| `TIDERIP_PORT` | `8686` | Web port |
| `TIDERIP_PASSWORD` | *(empty)* | Optional password for the web page |
| `TIDERIP_ALLOWED_NETWORKS` | private ranges | Comma-separated networks allowed to connect |
| `TIDERIP_ALLOWED_HOSTS` | *(empty)* | Extra hostnames you open TideRip by |
| `TIDERIP_MUSIC_DIR` | `/music` | Default download folder inside the container |
| `UMASK` | `000` | Permission mask for downloaded files |

| Volume | What's in it |
|---|---|
| `/config` | Settings, Tidal sign-in, streamrip config, download history, caches |
| `/music` | Your music share (downloads go here) |

Running behind Mullvad with gluetun: see [`docker-compose.yml`](docker-compose.yml) or Part 3 of the install guide.

## Updating

GitHub Actions builds `ghcr.io/trev9575/tiderip:latest` on every push to `main`, and again every Monday to pick up
the latest streamrip. On Unraid: **Docker → Check for Updates → apply update**. Settings are kept.

## Development

```bash
pip install "streamrip @ https://github.com/nathom/streamrip/archive/refs/heads/dev.zip"
python -m tiderip            # http://localhost:8686
```

The web UI is plain HTML/CSS/JS in `tiderip/web/` with no build step. `tiderip/core.py` holds the Tidal, download,
suggestion, Plex and Deezer logic, and `tiderip/server.py` is the aiohttp server.

## Notes

- Requires a paid Tidal subscription. Download only what your subscription and local law allow.
- Built on [streamrip](https://github.com/nathom/streamrip) (GPL-3.0), so TideRip is GPL-3.0 as well. See
  [LICENSE](LICENSE). Not affiliated with Tidal, Deezer, Plex or Mullvad.
