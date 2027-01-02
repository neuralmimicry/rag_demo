# syntax=docker/dockerfile:1
ARG TARGET_PAGE_SIZE=4k
#
# Refiner Containerfile
# ---------------------
# Goal:
#   Build a lean runtime image for the Refiner API/runtime stack.
#
# Workflow:
#   1. Use a Python slim Debian base image.
#   2. Install build-time packages only in the builder stage.
#   3. Create and populate a Python virtual environment under /opt/venv.
#   4. Copy the source tree, generate build metadata, and create the Refiner
#      capabilities report at build time.
#   5. Remove development-only files from the image context.
#   6. Optionally compile Python files to legacy .pyc files and remove .py
#      source files, matching the original image-hardening/size-reduction intent.
#   7. Copy only the prepared application and virtual environment into a smaller
#      non-root runtime stage.
#
# Notes:
#   - Comments use UK English.
#   - The image defaults to Europe/London timezone settings.
#   - Package lists are intentionally split between build and runtime stages to
#     avoid carrying compiler toolchains into production.
#   - This file avoids BuildKit-only cache mounts so that it remains friendly to
#     Docker, Podman and Buildah-style workflows.

ARG BASE_IMAGE=python:3.11-slim-bookworm
# Debian Bookworm's rustc/cargo (1.63/1.65) cannot read Cargo.lock format 4.
# Keep the acceptance-test toolchain reproducible and independent of Debian's
# slower-moving packages while retaining the Python base image for Refiner.
ARG RUST_TOOLCHAIN_IMAGE=docker.io/library/rust:1.88.0-bookworm

# -----------------------------------------------------------------------------
# Shared defaults
# -----------------------------------------------------------------------------
# Keep these ARG values before each FROM if they need to be reused across stages.
ARG APP_HOME=/app
ARG APP_USER=refiner
ARG APP_UID=10001
ARG APP_GID=10001
ARG TZ=Europe/London

# -----------------------------------------------------------------------------
# Builder stage: install dependencies, prepare source and generate metadata.
# -----------------------------------------------------------------------------
FROM ${BASE_IMAGE} AS builder

ARG BUILD_NUMBER=0
ARG GIT_COMMIT=unknown
ARG APP_HOME
ARG TZ

# Set Python and Debian defaults early so every following command inherits them.
# PYTHONDONTWRITEBYTECODE avoids stray __pycache__ creation during the build.
# PYTHONUNBUFFERED keeps container logs immediate and Kubernetes-friendly.
ENV DEBIAN_FRONTEND=noninteractive \
    TZ=${TZ} \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:${PATH}"

WORKDIR /src

# Build-only packages are deliberately kept out of the final runtime image.
# Runtime-linked development headers are needed here because several Python
# packages may compile native extensions during pip installation.
ARG BUILD_PACKAGES="\
    bash \
    ca-certificates \
    curl \
    ffmpeg \
    git \
    tini \
    tzdata \
    build-essential \
    gcc \
    g++ \
    libffi-dev \
    libssl-dev \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    libfreetype6-dev \
    libpng-dev \
    pkg-config \
    ocl-icd-libopencl1 \
    ocl-icd-opencl-dev \
    opencl-headers \
    clinfo"

# Copy dependency metadata before the full source tree to maximise layer reuse.
COPY requirements.txt /tmp/requirements.txt

RUN set -eux; \
    # Defensive clean-up: avoid accidentally pulling from Debian proposed repos. \
    sed -i '/-proposed/d' /etc/apt/sources.list /etc/apt/sources.list.d/*.list 2>/dev/null || true; \
    apt-get update; \
    apt-get install -y --no-install-recommends ${BUILD_PACKAGES}; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime; \
    echo "${TZ}" > /etc/timezone; \
    python3 -m venv "${VIRTUAL_ENV}"; \
    test -x "${VIRTUAL_ENV}/bin/python"; \
    "${VIRTUAL_ENV}/bin/python" -m pip install --upgrade pip setuptools wheel; \
    "${VIRTUAL_ENV}/bin/python" -m pip install --requirement /tmp/requirements.txt; \
    rm -f /tmp/requirements.txt; \
    rm -rf /var/lib/apt/lists/*

# Copy the application after dependency installation to avoid reinstalling
# packages whenever application-only files change.
COPY . /src

# Write reproducible build metadata. BUILD_NUMBER is normalised so downstream
# tooling can safely parse it as JSON numeric data even if CI passes a bad value.
RUN set -eux; \
    case "${BUILD_NUMBER}" in \
        ''|*[!0-9]*) build_number=0 ;; \
        *) build_number="${BUILD_NUMBER}" ;; \
    esac; \
    git_commit="${GIT_COMMIT:-unknown}"; \
    printf '{"build_number":%s,"commit":"%s"}\n' "${build_number}" "${git_commit}" > /src/.refiner-build.json

# Generate the application capability report during the image build. This bakes a
# snapshot of repository capability metadata into the runtime image.
RUN set -eux; \
    mkdir -p /src/data; \
    printf '%s\n' \
        "import json" \
        "from refiner.runtime.capability_analyzer import analyse_repo" \
        "" \
        "with open('/src/data/capabilities_report.json', 'w', encoding='utf-8') as handle:" \
        "    json.dump(analyse_repo('/src'), handle, ensure_ascii=True)" \
        > /tmp/generate_capabilities.py; \
    PYTHONPATH=/src python /tmp/generate_capabilities.py; \
    rm -f /tmp/generate_capabilities.py

# Remove files that are useful during development but should not be included in
# the runtime image. Keep this list explicit so accidental future exclusions are
# easier to review during code review.
RUN set -eux; \
    rm -rf \
        /src/.agent \
        /src/.github \
        /src/.idea \
        /src/.pytest_cache \
        /src/.research_cache \
        /src/.venv \
        /src/venv \
        /src/job_data \
        /src/tests; \
    rm -f \
        /src/confluence_report.html \
        /src/gantt_projects.html \
        /src/jira_report.html \
        /src/kpis.html \
        /src/output.md; \
    find /src -maxdepth 1 -type f \( \
        -name '*.md' -o \
        -name 'CHANGELOG' -o \
        -name 'Containerfile' -o \
        -name 'LICENSE' -o \
        -name 'pyproject.toml' -o \
        -name 'requirements.txt' \
    \) -delete

# The original Containerfile compiled Python to legacy .pyc and removed .py
# files. That can reduce source exposure and image size, but it makes debugging
# harder and can break code that expects source files to exist. Keep the original
# behaviour as the default, but allow CI/development builds to opt out with:
#   --build-arg STRIP_PY_SOURCES=0
ARG STRIP_PY_SOURCES=1
RUN set -eux; \
    printf '%s\n' \
        "import compileall" \
        "import os" \
        "import pathlib" \
        "import shutil" \
        "" \
        "if os.environ.get('STRIP_PY_SOURCES') == '1':" \
        "    root = pathlib.Path('/src')" \
        "    compileall.compile_dir(str(root), force=True, quiet=1, legacy=True)" \
        "    for path in root.rglob('*.py'):" \
        "        path.unlink()" \
        "    for cache_dir in sorted(root.rglob('__pycache__'), reverse=True):" \
        "        shutil.rmtree(cache_dir)" \
        > /tmp/strip_py_sources.py; \
    STRIP_PY_SOURCES="${STRIP_PY_SOURCES}" python /tmp/strip_py_sources.py; \
    rm -f /tmp/strip_py_sources.py

# Validate expected executable assets before copying into the runtime image.
RUN set -eux; \
    test -f /src/container/entrypoint.sh; \
    test -f /src/scripts/start_refiner_stack.sh; \
    test -f /src/container/nvidia-smi; \
    chmod 0755 /src/container/entrypoint.sh /src/scripts/start_refiner_stack.sh; \
    install -m 0755 /src/container/nvidia-smi /usr/local/bin/nvidia-smi

# -----------------------------------------------------------------------------
# Rust toolchain stage: provide a pinned compiler for compiled-language jobs.
# -----------------------------------------------------------------------------
FROM ${RUST_TOOLCHAIN_IMAGE} AS rust-toolchain

# Cargo's formatter is a separately distributed rustup component. Refiner's
# strict acceptance checks invoke `cargo fmt --check`, so install and verify it
# before the toolchain is copied into the runtime image.
RUN set -eux; \
    rustup component add rustfmt; \
    cargo fmt --version

# -----------------------------------------------------------------------------
# Runtime stage: install only runtime OS packages and run as a non-root user.
# -----------------------------------------------------------------------------
FROM ${BASE_IMAGE} AS runtime

ARG BASE_IMAGE
ARG TARGET_PAGE_SIZE
ARG APP_HOME
ARG APP_USER
ARG APP_UID
ARG APP_GID
ARG TZ

LABEL org.opencontainers.image.page-size="${TARGET_PAGE_SIZE}" \
      org.opencontainers.image.title="Refiner" \
      org.opencontainers.image.description="Refiner API/runtime image for Podman and Kubernetes" \
      org.opencontainers.image.source="https://github.com/neuralmimicry/rag_demo" \
      org.opencontainers.image.url="https://github.com/neuralmimicry/rag_demo" \
      org.opencontainers.image.vendor="NeuralMimicry" \
      org.opencontainers.image.base.name="${BASE_IMAGE}"

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=${TZ} \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv \
    CARGO_HOME=/home/${APP_USER}/.cargo \
    RUSTUP_HOME=/usr/local/rustup \
    PATH="/usr/local/cargo/bin:/opt/venv/bin:${PATH}" \
    REFINER_HOST=0.0.0.0 \
    REFINER_PORT=5001 \
    REFINER_FRONTEND_HOST=0.0.0.0 \
    REFINER_FRONTEND_PORT=8080 \
    REFINER_JOB_DIR=/app/job_data \
    REFINER_CAPABILITIES_REPORT_PATH=/app/data/capabilities_report.json \
    REFINER_STATE_DIR=/tmp/refiner/state \
    REFINER_SKILLS_INDEX_PATH=/tmp/refiner/state/skills \
    REFINER_PYTHON=/opt/venv/bin/python-service

WORKDIR ${APP_HOME}

# Refiner executes acceptance checks in the runtime container, including for
# repositories written in compiled languages. Keep the complete, non-header
# toolchains here; otherwise a C/C++/Go/Rust/Kotlin job could be reported as
# complete without actually running its language-appropriate verification.
ARG RUNTIME_PACKAGES="\
    bash \
    ca-certificates \
    curl \
    ffmpeg \
    git \
    build-essential \
    cmake \
    ninja-build \
    golang-go \
    openjdk-17-jdk-headless \
    kotlin \
    maven \
    gradle \
    nodejs \
    npm \
    tini \
    tzdata \
    libffi8 \
    libssl3 \
    libjpeg62-turbo \
    zlib1g \
    libfreetype6 \
    libpng16-16 \
    ocl-icd-libopencl1 \
    clinfo"

RUN set -eux; \
    sed -i '/-proposed/d' /etc/apt/sources.list /etc/apt/sources.list.d/*.list 2>/dev/null || true; \
    apt-get update; \
    apt-get install -y --no-install-recommends ${RUNTIME_PACKAGES}; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime; \
    echo "${TZ}" > /etc/timezone; \
    groupadd --gid "${APP_GID}" "${APP_USER}"; \
    useradd \
        --uid "${APP_UID}" \
        --gid "${APP_GID}" \
        --create-home \
        --shell /bin/sh \
        "${APP_USER}"; \
    mkdir -p "${REFINER_JOB_DIR}" /tmp/refiner; \
    rm -rf /var/lib/apt/lists/*

# Two programs hold what a job's commands, which run as the same user, must
# not read: tini, process 1, keeps the container's environment, and
# server-side git carries a job's push credential.  The kernel starts a
# program this user cannot read as non-dumpable, so its /proc environment,
# file descriptors and memory are closed to other processes of the user
# (REFINER-G04).  Only ELF binaries change; git's shell and Perl helpers must
# stay readable to run.
RUN set -eux; \
    for f in /usr/bin/tini /usr/bin/git /usr/lib/git-core/*; do \
        if [ -f "$f" ] && [ ! -L "$f" ] && [ "$(head -c 4 "$f" | tail -c 3)" = "ELF" ]; then \
            chmod 0711 "$f"; \
        fi; \
    done; \
    stat -c '%a %n' /usr/bin/tini /usr/bin/git /usr/lib/git-core/git-remote-http

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /src ${APP_HOME}
COPY --from=builder /usr/local/bin/nvidia-smi /usr/local/bin/nvidia-smi
COPY --from=rust-toolchain /usr/local/cargo/bin /usr/local/cargo/bin
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup

# The code belongs to root and the service cannot write to it. What it writes
# goes to the job folder, its home and /tmp/refiner. Its own processes use an
# interpreter that it cannot read, for the same reason as tini above; a job's
# commands use the ordinary `python`.
RUN set -eux; \
    install -m 0711 "$(readlink -f "${VIRTUAL_ENV}/bin/python")" "${REFINER_PYTHON}"; \
    mkdir -p "${CARGO_HOME}" "${REFINER_JOB_DIR}" "${REFINER_STATE_DIR}"; \
    chmod -R go-w "${APP_HOME}"; \
    chown -R "${APP_UID}:${APP_GID}" "${REFINER_JOB_DIR}" "${CARGO_HOME}" /tmp/refiner; \
    rustc --version; \
    cargo --version; \
    cargo fmt --version

EXPOSE 5001 8080

# Persist user-created or job-generated data outside the immutable image layer.
VOLUME ["/app/job_data"]

USER ${APP_UID}:${APP_GID}

# The build fails if the service's own user could read the environment of
# process 1 or of the service, or write to the code.
RUN set -eu; \
    sh /app/container/check-init-environment.sh /usr/bin/tini --; \
    sh /app/container/check-init-environment.sh "${REFINER_PYTHON}" -c 'import subprocess, sys; import flask, refiner.runtime.env; subprocess.run(sys.argv[1:])'; \
    sh /app/container/check-code-folder.sh "${APP_HOME}" "${REFINER_JOB_DIR}"; \
    sh /app/container/check-code-folder.sh "${VIRTUAL_ENV}"

# Health check the local API endpoint. The long start period allows for slower
# first starts on CPU-only or constrained single-node environments.
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${REFINER_PORT:-5001}/api/health" >/dev/null || exit 1'

ENTRYPOINT ["/usr/bin/tini", "--", "/app/container/entrypoint.sh"]
CMD ["full"]

# Revision label last so changing the commit does not invalidate cached layers.
ARG GIT_COMMIT=unknown
LABEL org.opencontainers.image.revision="${GIT_COMMIT}"
