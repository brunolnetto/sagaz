# sagaz with the extras this template needs (the compose file sets them), and FastAPI
# with uvicorn to run the services of ./services, mounted at /app.
#
# SAGAZ_SOURCE empty installs sagaz from PyPI. Any pip requirement URL or path installs
# that build instead, for example a git archive:
#   SAGAZ_SOURCE=https://github.com/brunolnetto/sagaz/archive/<commit>.tar.gz
FROM python:3.14-slim

ARG SAGAZ_EXTRAS=redis
ARG SAGAZ_SOURCE=
RUN if [ -n "$SAGAZ_SOURCE" ]; then spec="sagaz[$SAGAZ_EXTRAS] @ $SAGAZ_SOURCE"; \
    else spec="sagaz[$SAGAZ_EXTRAS]"; fi \
    && pip install --no-cache-dir "$spec" "fastapi>=0.128.0" "uvicorn>=0.34.0"

RUN useradd --create-home --uid 1000 sagaz
USER sagaz
WORKDIR /home/sagaz
ENV PYTHONUNBUFFERED=1
# Each service is a FastAPI app on this port (uvicorn <service>:app).
EXPOSE 8000

