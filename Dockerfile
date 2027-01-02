# ── ffmpeg: the pinned LGPL build from our mirror release ────────────────────
# Fails the build while packaging/ffmpeg/ffmpeg_pin.json is a placeholder.
FROM python:3.12-slim AS ffmpeg-fetch
ARG TARGETARCH
COPY packaging/ffmpeg/ /packaging/
RUN case "$TARGETARCH" in amd64) p=linux-x64;; arm64) p=linux-arm64;; *) echo "no ffmpeg for $TARGETARCH" >&2; exit 1;; esac \
    && python /packaging/fetch_ffmpeg.py --platform "$p" --out /out/ffmpeg --notices-dir /notices


# ── Stage 1: Build the Vue frontend ──────────────────────────────────────────
FROM node:24-slim AS frontend-builder

WORKDIR /build/frontend
COPY frontend/package*.json ./
RUN npm ci

COPY frontend/ ./
# Copy pyproject.toml so Vite can read the version at build time
COPY pyproject.toml /build/pyproject.toml
RUN npm run build


# ── Stage 2: Runtime image (CPU-only) ────────────────────────────────────────
FROM python:3.12-slim AS runtime-cpu

# Prevent interactive prompts during apt installs
ENV DEBIAN_FRONTEND=noninteractive

# System libraries required by OpenCV, Pillow-HEIF, insightface, etc.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    libheif-dev \
    libde265-dev \
    libx265-dev \
    curl \
    openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ── Install Python deps in a venv ─────────────────────────────────────────────
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Upgrade pip/wheel
RUN pip install --no-cache-dir --upgrade pip wheel setuptools

# Dependencies: pyproject.toml's, installed the way CI installs them
# (.github/actions/setup-backend): torch and torchvision first, at pyproject's
# specifiers, from the CPU wheel index (much smaller than the CUDA build). Only
# those two may come from that index: its copies of their dependencies lag PyPI
# (filelock and setuptools with known advisories). So the rest re-resolves
# every dependency from PyPI (eager), with torch and torchvision held to the
# exact +cpu builds just installed.
COPY pyproject.toml /tmp/pyproject.toml
RUN python -c "import tomllib; print('\\n'.join(tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/deps.txt \
    && pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
        $(grep -E '^torch(vision)?[~=<>]' /tmp/deps.txt) \
    && pip freeze | grep -E '^torch(vision)?==' > /tmp/torch-pins.txt \
    && pip install --no-cache-dir --upgrade --upgrade-strategy eager -r /tmp/deps.txt \
        -c /tmp/torch-pins.txt \
    && rm /tmp/pyproject.toml /tmp/deps.txt /tmp/torch-pins.txt

# Remove build tools — not needed at runtime
RUN apt-get purge -y --auto-remove build-essential && rm -rf /var/lib/apt/lists/*


# ── Non-root user ─────────────────────────────────────────────────────────────
RUN groupadd -f -g 10001 pixlstash \
    && useradd -r -u 10001 -g 10001 -m -d /home/pixlstash pixlstash \
    && chown -R pixlstash:pixlstash /app

# ── Copy application source ───────────────────────────────────────────────────
COPY --chown=pixlstash:pixlstash pyproject.toml setup.py MANIFEST.in alembic.ini ./
COPY --chown=pixlstash:pixlstash pixlstash/ pixlstash/
# The ComfyUI-PixlStash nodes, read in place by the editable install below
# (comfyui_pack_service checks /app/integrations first). Needs the submodule
# checked out; the smoke test below fails the build when it is empty.
COPY --chown=pixlstash:pixlstash integrations/ComfyUI-PixlStash integrations/ComfyUI-PixlStash

# Install the pixlstash package itself (no deps — already installed above)
RUN pip install --no-cache-dir --no-deps -e .

# Smoke test: import the server exactly as the entrypoint will. The pip list
# above is hand-maintained and the install is --no-deps, so a dependency added
# to pyproject.toml but not to that list produces a green build and an image
# that dies on start-up (send2trash did, in v1.10.0). This fails the build
# instead, before anything is tagged or pushed.
# It also asserts the image carries the ComfyUI nodes: without the submodule
# the COPY above copies an empty folder and the app offers no node install.
RUN python -c "import pixlstash.server; from pixlstash.services.comfyui_pack_service import bundled_pack; assert bundled_pack(), 'ComfyUI-PixlStash nodes missing: run git submodule update --init'"

# Copy the pre-built frontend into the package's expected location.
# Vite outDir is ../pixlstash/frontend/dist relative to /build/frontend.
COPY --chown=pixlstash:pixlstash --from=frontend-builder /build/pixlstash/frontend/dist pixlstash/frontend/dist/

# ffmpeg (LGPL, run as a separate program) plus its licence and source notice.
COPY --from=ffmpeg-fetch /out/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg-fetch /notices/ /usr/share/doc/ffmpeg-lgpl/
# By absolute path, so a console script in /opt/venv/bin cannot shadow it.
ENV PIXLSTASH_FFMPEG=/usr/local/bin/ffmpeg

# ── Entrypoint ────────────────────────────────────────────────────────────────
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

USER pixlstash

# Ensure $HOME always points at the mounted volume regardless of which UID
# --user maps to at runtime (the UID may match a different user in /etc/passwd).
ENV HOME=/home/pixlstash
ENV PIXLSTASH_DOCKER_VARIANT=cpu

# Volume for persistent data
VOLUME ["/home/pixlstash"]

EXPOSE 9537

ENTRYPOINT ["docker-entrypoint.sh"]

# GPU image is intentionally maintained in Dockerfile.gpu.
