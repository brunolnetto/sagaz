# sagaz with what the services need: FastAPI, Redis Streams and a SQLite saga log.
# SAGAZ_SOURCE empty installs sagaz from PyPI; any pip requirement URL or path installs
# that build instead, for example a git archive of a commit.
FROM python:3.14-slim

ARG SAGAZ_SOURCE=
RUN if [ -n "$SAGAZ_SOURCE" ]; then spec="sagaz[fastapi,redis,sqlite] @ $SAGAZ_SOURCE"; \
    else spec="sagaz[fastapi,redis,sqlite]"; fi \
    && pip install --no-cache-dir "$spec"

WORKDIR /app
ENV PYTHONUNBUFFERED=1
