# =============================================================================
# OpenMagic AI - Multi-Stage Docker Build
# =============================================================================
# Stage 1: Build React frontend
# Stage 2: Ubuntu runtime with Python backend + built frontend
# =============================================================================

# Global ARG — must be declared before any FROM that uses it
# Ubuntu 24.04 LTS ships Python 3.12 natively.
# For 22.04, you'd need: add-apt-repository ppa:deadsnakes/ppa && apt install python3.12
ARG UBUNTU_VERSION=24.04

# ---------------------------------------------------------------------------
# Stage 1: Build frontend (React 19 + Vite)
# ---------------------------------------------------------------------------
FROM node:24-bookworm AS frontend-build

WORKDIR /build

# Copy root package files first for layer caching (npm workspaces)
COPY package.json package-lock.json ./

# Copy only the frontend workspace package.json for dependency resolution
COPY apps/frontend-web/package.json apps/frontend-web/

# Install dependencies (workspace-aware)
RUN npm ci --workspace=apps/frontend-web

# Copy frontend source
COPY apps/frontend-web/ apps/frontend-web/

# Build → outputs to apps/web-server/static/
# (vite.config.ts: build.outDir = '../web-server/static')
RUN mkdir -p apps/web-server/static && \
    cd apps/frontend-web && npm run build

# ---------------------------------------------------------------------------
# Stage 2: Runtime (Ubuntu + Python)
# ---------------------------------------------------------------------------
FROM ubuntu:${UBUNTU_VERSION} AS runtime

ENV DEBIAN_FRONTEND=noninteractive

# System packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    python3-pip \
    python3-dev \
    git \
    curl \
    wget \
    unzip \
    ca-certificates \
    build-essential \
    libffi-dev \
    libssl-dev \
    iptables \
    gosu \
    gpg \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI (gh) — from official apt repository
RUN wget -qO- https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        | tee /usr/share/keyrings/githubcli-archive-keyring.gpg > /dev/null \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
    && apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user with tty group (needed for PTY terminal access)
RUN useradd -m -s /bin/bash -G tty openmagicai

# Project directory (matches the plan: /home/projects/OpenMagic AI — quote all paths, name has a space)
RUN mkdir -p "/home/projects/OpenMagic AI" && \
    chown -R openmagicai:openmagicai /home/projects

# Copy project files
COPY --chown=openmagicai:openmagicai . "/home/projects/OpenMagic AI/"

# Copy built frontend from Stage 1
COPY --from=frontend-build --chown=openmagicai:openmagicai \
    /build/apps/web-server/static/ \
    "/home/projects/OpenMagic AI/apps/web-server/static/"

# Copy Node.js from the frontend build stage so it's available at runtime
# (needed for npm install -g @anthropic-ai/claude-code)
COPY --from=frontend-build /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend-build /usr/local/lib/node_modules/ /usr/local/lib/node_modules/
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Copy entrypoint script (runs as root to set up iptables, then drops to openmagicai)
COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Switch to non-root user for remaining setup
USER openmagicai

# Configure npm global installs to go to user-writable directory
# (non-root user can't write to /usr/local/lib/node_modules)
RUN mkdir -p /home/openmagicai/.npm-global && \
    npm config set prefix /home/openmagicai/.npm-global

# Create single Python venv (both web-server and backend share it,
# because agent_service.py spawns backend scripts via sys.executable)
RUN python3 -m venv "/home/projects/OpenMagic AI/.venv"

# Install both requirements into the same venv
# (requirements-claude.txt adds the OPTIONAL Claude Agent SDK path;
# the stack runs OpenAI-first without it)
RUN "/home/projects/OpenMagic AI/.venv/bin/pip" install --no-cache-dir \
    -r "/home/projects/OpenMagic AI/apps/web-server/requirements.txt" \
    -r "/home/projects/OpenMagic AI/apps/backend/requirements.txt" \
    -r "/home/projects/OpenMagic AI/apps/backend/requirements-claude.txt"

# Git config (required for worktree operations inside the container)
RUN git config --global user.name "OpenMagic AI" && \
    git config --global user.email "openmagicai@container"

# Create data directory for persistent state
RUN mkdir -p /home/openmagicai/.openmagic-ai

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
ENV APP_HOST=0.0.0.0 \
    APP_PORT=3101 \
    APP_BACKEND_PATH="/home/projects/OpenMagic AI/apps/backend" \
    APP_PROJECTS_DATA_DIR=/home/openmagicai/.openmagic-ai \
    APP_DEFAULT_SHELL=/bin/bash \
    PYTHONUNBUFFERED=1 \
    # npm global bin + venv Python on PATH
    PATH="/home/openmagicai/.npm-global/bin:/home/projects/OpenMagic AI/.venv/bin:$PATH"

EXPOSE 3101

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:3101/api/health || exit 1

WORKDIR "/home/projects/OpenMagic AI/apps/web-server"

# Switch back to root for firewall setup; entrypoint drops to openmagicai via gosu
USER root

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "server.main"]
