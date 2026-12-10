ARG MYFLIX_RUNTIME=runtime

FROM ghcr.io/astral-sh/uv:0.13.6 AS uv
FROM python:3.12.12-slim-trixie AS dependencies

ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    UV_NO_CACHE=1
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends git build-essential libffi-dev libssl-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
COPY scripts/setup.py scripts/
RUN python scripts/setup.py && rm -rf .vibravid/.git

FROM python:3.12.12-slim-trixie AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix qrencode unzip \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 1000 -g 1000 /var/lib/myflix /var/lib/myflix/library

FROM scratch AS widevine-arm64
ADD --checksum=sha256:0e87823a228246f4f1c7c90ac48c5f888d0607d028ac0ffd17fe610d548f5bb3 https://archive.raspberrypi.com/debian/pool/main/w/widevine/libwidevinecdm0_4.10.2662.3+1_arm64.deb /widevine.deb

FROM runtime AS spotify-relay
RUN --mount=type=bind,from=widevine-arm64,source=/widevine.deb,target=/tmp/widevine.deb \
    test "$(dpkg --print-architecture)" = arm64 \
    && apt-get update \
    && apt-get install -y --no-install-recommends chromium pulseaudio pulseaudio-utils lame libnss3-tools /tmp/widevine.deb \
    && rm -rf /var/lib/apt/lists/*

FROM ${MYFLIX_RUNTIME} AS myflix
WORKDIR /app
COPY --from=dependencies /app/.venv .venv/
COPY --from=dependencies /app/.vibravid .vibravid/
COPY pyproject.toml ./
COPY myflix/ myflix/
COPY deploy/limited_process.py deploy/vibravid_publish.py deploy/
ENV PATH="/app/.venv/bin:${PATH}" \
    HOME=/var/lib/myflix \
    MYFLIX_DATA=/var/lib/myflix \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 1000:1000
EXPOSE 8090
HEALTHCHECK --interval=10s --timeout=4s --start-period=130s \
    CMD ["python", "-c", "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8090/health', timeout=2).close()"]
CMD ["sh", "-c", "umask 077; exec python -m myflix"]
