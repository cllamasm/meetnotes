FROM python:3.12-slim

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
