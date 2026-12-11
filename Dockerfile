# Container image for the ledger service, worker and migrations.
#
# NOT EXECUTED: this file was written for a standard Docker (BuildKit) build and has not been
# built or run as part of this repository's checks. Review it before the first build.
#
#   docker build -t ledger:local .
#   docker run --env-file .env -p 127.0.0.1:18400:18400 ledger:local serve
#
# Stages: "build" resolves the locked dependencies with uv and installs the project (not
# editable) into /app/.venv; "runtime" copies only that environment plus the example rule set
# and mapping profiles, and runs as an unprivileged user.

ARG PYTHON_IMAGE=python:3.12-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.14

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first, so source changes do not invalidate this layer.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM ${PYTHON_IMAGE} AS runtime
RUN groupadd --system --gid 10001 ledger \
 && useradd --system --uid 10001 --gid ledger --home-dir /app --no-create-home \
      --shell /usr/sbin/nologin ledger
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY examples/rulesets ./examples/rulesets
COPY examples/profiles ./examples/profiles
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LEDGER_HTTP_HOST=0.0.0.0 \
    LEDGER_HTTP_PORT=18400 \
    LEDGER_LOG_FORMAT=json \
    LEDGER_RULESET_PATH=/app/examples/rulesets/default.toml \
    LEDGER_PROFILE_DIR=/app/examples/profiles
USER 10001:10001
EXPOSE 18400
# Liveness only (no database access): GET /api/v1/healthz on the configured port.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/v1/healthz' % os.environ.get('LEDGER_HTTP_PORT', '18400'), timeout=4)"]
ENTRYPOINT ["ledger"]
CMD ["serve"]
