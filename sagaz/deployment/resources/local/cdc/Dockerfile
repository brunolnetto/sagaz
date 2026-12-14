# sagaz with the extras this template needs; the compose file sets them.
#
# SAGAZ_SOURCE empty installs sagaz from PyPI. Any pip requirement URL or path installs
# that build instead, for example a git archive:
#   SAGAZ_SOURCE=https://github.com/brunolnetto/sagaz/archive/<commit>.tar.gz
FROM python:3.14-slim

ARG SAGAZ_EXTRAS=postgres,kafka,cdc
ARG SAGAZ_SOURCE=
RUN if [ -n "$SAGAZ_SOURCE" ]; then spec="sagaz[$SAGAZ_EXTRAS] @ $SAGAZ_SOURCE"; \
    else spec="sagaz[$SAGAZ_EXTRAS]"; fi \
    && pip install --no-cache-dir "$spec"

RUN useradd --create-home --uid 1000 sagaz
USER sagaz
WORKDIR /home/sagaz
ENV PYTHONUNBUFFERED=1

# The outbox worker (sagaz/core/outbox/worker.py), configured by the environment.
CMD ["python", "-m", "sagaz.core.outbox.worker"]
