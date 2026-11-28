# TideRip - browser UI for downloading from Tidal, built on streamrip.
FROM python:3.12-slim

ARG VERSION=dev
ARG STREAMRIP_REF=dev
ENV TIDERIP_VERSION=${VERSION} \
    PYTHONUNBUFFERED=1 \
    HOME=/config \
    XDG_CONFIG_HOME=/config \
    TIDERIP_MUSIC_DIR=/music \
    TIDERIP_PORT=8686 \
    UMASK=000

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# streamrip (and with it aiohttp, mutagen, ...). Rebuilt weekly by GitHub Actions to pick up fixes.
RUN pip install --no-cache-dir "streamrip @ https://github.com/nathom/streamrip/archive/refs/heads/${STREAMRIP_REF}.zip"

WORKDIR /app
COPY tiderip /app/tiderip

# Unraid convention: run as nobody:users (99:100) so files on your shares have the usual owner.
RUN mkdir -p /config /music && chown -R 99:100 /config /music
USER 99:100

EXPOSE 8686
VOLUME ["/config"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8686/api/version', timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "sh", "-c", "umask ${UMASK} && exec python -m tiderip"]
