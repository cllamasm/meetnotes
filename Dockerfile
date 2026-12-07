FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MEETNOTES_DB_PATH=/data/meetnotes.db \
    MEETNOTES_MARKDOWN_DIR=/data/notes

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . \
    && useradd --create-home --uid 1000 meetnotes \
    && mkdir -p /data \
    && chown meetnotes:meetnotes /data

USER meetnotes
WORKDIR /data
VOLUME ["/data"]

ENTRYPOINT ["meetnotes"]
CMD ["run"]


# The all-local stack (compose.local.yml): the same image plus Claude Code, so the
# claude-cli provider can use the Claude subscription you log in with inside the container.
# The login lives in /home/meetnotes, which compose.local.yml keeps in a volume, so the
# binary is installed outside it. Pin a version with --build-arg CLAUDE_CODE_VERSION=x.y.z.
FROM base AS local

ARG CLAUDE_CODE_VERSION=stable
ENV DISABLE_AUTOUPDATER=1

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE_CODE_VERSION" \
    && cp -L /root/.local/bin/claude /usr/local/bin/claude \
    && rm -rf /root/.local /root/.claude /root/.claude.json \
    && claude --version
USER meetnotes


# Default build target (docker-compose.yml, plain `docker build .`): no Claude Code.
FROM base
