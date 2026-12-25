# The image of the tour's choreography services: sagaz, FastAPI and uvicorn. Each step's
# docker-compose.yaml builds it and mounts the step's folder at /app.
#
# SAGAZ_SOURCE empty installs sagaz from PyPI. Any pip requirement URL or path installs
# that build instead, for example a git archive:
#   SAGAZ_SOURCE=https://github.com/brunolnetto/sagaz/archive/<commit>.tar.gz
FROM python:3.14-slim

ARG SAGAZ_SOURCE=
RUN if [ -n "$SAGAZ_SOURCE" ]; then spec="sagaz[redis,sqlite] @ $SAGAZ_SOURCE"; \
    else spec="sagaz[redis,sqlite]"; fi \
    && pip install --no-cache-dir "$spec" fastapi uvicorn httpx

RUN useradd --create-home --uid 1000 sagaz
USER sagaz
# Each service keeps its saga log here, in a SQLite file of its own.
WORKDIR /home/sagaz
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
