# syntax=docker/dockerfile:1
#
# One image, two roles (docker compose picks the role with `command:`):
#
#   webhook  -> uvicorn webhook_receiver:app --host 0.0.0.0 --port 8000   (image default)
#   chartbot -> python trading_bot.py                                     (compose profile "chartbot")
#
# Because the chart bot drives a real browser, Chromium *and* a version-matched
# chromedriver are baked in system-wide. Nothing is downloaded at run time:
# a locked-down VPS may block the chromedriver download, and webdriver-manager
# writing to ~/.wdm inside a container is fragile. tradingview_monitor.py reads
# CHROME_BIN / CHROMEDRIVER_PATH (set below) and skips webdriver-manager when
# they point at real executables.
#
# The webhook role never imports selenium, so the browser adds image size but
# not start-up time - uvicorn is serving within a second.

ARG PYTHON_VERSION=3.12


# ---------------------------------------------------------------------------
# Stage 1 - build the Python environment
# ---------------------------------------------------------------------------
# Dependencies are installed into a self-contained virtualenv that is copied
# whole into the runtime stage, so pip, its caches and any compiler used for a
# source build stay behind in this throwaway stage.
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1

# Everything in requirements.txt normally resolves to a manylinux wheel; the
# toolchain is only insurance for an sdist fallback on an odd architecture.
RUN apt-get update \
 && apt-get install --no-install-recommends -y \
      build-essential \
 && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

# Copied on its own so the (slow) dependency layer is cached and only rebuilt
# when requirements.txt itself changes - editing application code must not
# trigger a reinstall.
COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --upgrade pip setuptools wheel \
 && python -m pip install -r /tmp/requirements.txt


# ---------------------------------------------------------------------------
# Stage 2 - runtime
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ARG APP_USER=app
ARG APP_UID=1000
ARG APP_GID=1000

# Debian ships chromium and chromium-driver from the same source package, so the
# browser and the driver are always version-matched - no runtime download, and
# no "This version of ChromeDriver only supports Chrome version N" surprises.
#
# libgl1 + libglib2.0-0 are required by opencv-python (cv2 imports libGL.so.1).
# fonts-liberation gives Chromium real fonts so chart text renders instead of
# tofu boxes in screenshots.
# tini reaps the chrome/chromedriver grandchildren the chart bot spawns, which
# would otherwise pile up as zombies under PID 1.
RUN apt-get update \
 && apt-get install --no-install-recommends -y \
      chromium \
      chromium-driver \
      fonts-liberation \
      libgl1 \
      libglib2.0-0 \
      tini \
      ca-certificates \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb

# Fail the build loudly here rather than at 3am on the VPS if Debian ever moves
# these binaries.
RUN set -eux; \
    test -x /usr/bin/chromium; \
    test -x /usr/bin/chromedriver; \
    /usr/bin/chromium --version; \
    /usr/bin/chromedriver --version

# Non-root runtime user. UID/GID 1000 matches the first ordinary user on a
# typical VPS, which keeps bind-mounted logs/ and screenshots/ writable without
# chmod 777.
RUN groupadd --gid "${APP_GID}" "${APP_USER}" \
 && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /bin/bash "${APP_USER}"

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME="/home/${APP_USER}" \
    # Consumed by tradingview_monitor.py: with these set it uses the system
    # chromedriver directly and never touches webdriver-manager.
    CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    # Container-appropriate defaults; override in .env / compose.
    HEADLESS=true \
    LOG_TO_FILE=false \
    LOG_LEVEL=INFO

WORKDIR /app

# The only two directories the application ever writes to.
RUN mkdir -p /app/logs /app/screenshots

# Application source last - it changes most often, so everything above stays
# cached. See .dockerignore for what is kept out (.env, venv/, .git/, ...).
#
# Copied ROOT-OWNED on purpose (no --chown here). This service is reachable
# from the internet and places real orders; if the process is ever compromised,
# a writable source tree lets the attacker rewrite webhook_receiver.py /
# order_manager.py and make the backdoor survive every restart. Root-owned
# 0755 source is readable and importable by the app user but not modifiable.
COPY . /app

# ...so the two output directories are handed back to the app user explicitly.
# Named volumes mounted at these paths inherit this ownership on first creation,
# which is what keeps them writable for a non-root process.
RUN chown -R "${APP_UID}:${APP_GID}" /app/logs /app/screenshots \
 && chmod 0755 /app

USER ${APP_USER}

# Documentation only. Compose must NOT publish this port: Caddy terminates TLS
# and proxies to webhook:8000 over the internal network.
EXPOSE 8000

# GET /health is unauthenticated and returns {"status":"ok"}. curl is not
# installed on purpose - the interpreter is already here and is one less package
# in the image.
# NOTE for the chartbot service: it has no HTTP listener, so compose should set
#   healthcheck: { disable: true }
# on that service.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# tini as PID 1: forwards SIGTERM for clean `docker compose down` and reaps
# orphaned browser processes.
ENTRYPOINT ["/usr/bin/tini", "--"]

# Default role is the webhook receiver; the chartbot service overrides this with
# `command: python trading_bot.py`.
CMD ["uvicorn", "webhook_receiver:app", "--host", "0.0.0.0", "--port", "8000"]
