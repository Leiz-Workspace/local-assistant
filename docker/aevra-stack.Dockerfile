# Aevra stack OS layer (ADR-201 section 2.5, slice S6). Both stacks run the app from this image.
# The repo .venv, apps, src, configs, scripts, models and the four voice roots are mounted read-only
# at their identical host paths by the stack compose files, so voice manifest paths match the native
# D74 runs byte for byte. The copy under /opt/aevra is a reference for operator tooling only.
#
# Both base images are pinned by digest; the build fails closed when a digest is not supplied:
#   docker build -f docker/aevra-stack.Dockerfile \
#     --build-arg UBUNTU_DIGEST=<sha256 hex of ubuntu:24.04> \
#     --build-arg UV_DIGEST=<sha256 hex of ghcr.io/astral-sh/uv:0.9.13> \
#     -t local-assistant/aevra-stack:local .
# After the build, audit the five venvs against the image with the paths mounted read-only:
#   docker run --rm --network none --read-only -v "$ROOT:$ROOT:ro" local-assistant/aevra-stack:local \
#     /usr/local/bin/aevra-audit-stack-image --root "$ROOT"
ARG UBUNTU_DIGEST
ARG UV_DIGEST

FROM ghcr.io/astral-sh/uv:0.9.13@sha256:${UV_DIGEST} AS uv

FROM ubuntu:24.04@sha256:${UBUNTU_DIGEST}

ARG DEBIAN_FRONTEND=noninteractive
ENV LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR=/dev/shm \
    UV_NO_CACHE=1 \
    UV_OFFLINE=1 \
    UV_PYTHON=/usr/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never

# The voice venvs are bound to /usr/bin/python3.12 3.12.3; the audit below refuses any other version.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3.12 \
        bubblewrap \
        util-linux \
        tini \
        poppler-utils \
        ffmpeg \
        git \
        libsndfile1 \
        libgomp1 \
        ca-certificates \
        tesseract-ocr \
        tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --chmod=0755 scripts/audit_stack_image.sh /usr/local/bin/aevra-audit-stack-image

# Build step: fail on a missing tool, a wrong Python, a setuid bwrap or a missing English tessdata.
RUN /usr/local/bin/aevra-audit-stack-image --tools-only

WORKDIR /opt/aevra
COPY pyproject.toml uv.lock alembic.ini ./
COPY apps ./apps
COPY src ./src
COPY configs ./configs
COPY scripts ./scripts
COPY migrations ./migrations
# Compose runs the container as the owner's uid, so every file must be world-readable and root-owned.
RUN chmod -R a+rX,go-w /opt/aevra

# Ubuntu 24.04 ships uid 1000 as "ubuntu"; compose overrides it with the owner's uid and gid.
USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/aevra-audit-stack-image", "--tools-only"]
