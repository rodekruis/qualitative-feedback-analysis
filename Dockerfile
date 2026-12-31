FROM python:3.13-slim
# The commit this image was built from. Passed with `--build-arg GIT_SHA=...`
# by the build/deploy workflows; defaults to "unknown" for a local
# `docker build` with no build-arg (e.g. the CI build-check job). Exposed at
# runtime via GET /v1/health so a live app names the exact commit it runs,
# independent of qfa.__version__ (which only changes on a semantic-release
# bump, not on every dev deploy).
ARG GIT_SHA=unknown
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
WORKDIR /app

# Force stdout/stderr unbuffered. Without this, Python block-buffers output
# that isn't attached to a TTY (always true in a container), so log lines can
# sit in a buffer indefinitely instead of reaching the App Service log
# pipeline in anything like real time.
ENV PYTHONUNBUFFERED=1 \
    GIT_SHA=${GIT_SHA}

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --no-editable --no-dev --frozen
COPY src/ src/
COPY alembic.ini ./
COPY alembic/ alembic/
COPY entrypoint.sh ./
RUN chmod +x entrypoint.sh && uv sync --no-editable --no-dev --frozen
EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
