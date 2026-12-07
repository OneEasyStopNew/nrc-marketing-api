# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.14-slim@sha256:930e1abba7c4e8f96ed93e8012c35d174d7732752731bbd5e8e757d7ec6f3966 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
# One-off jobs, as the database owner: `python -m scripts.seed_demo`, `scripts.grant_access`
# and `scripts.ensure_db_roles` (the deploy's migration job).
COPY scripts ./scripts

FROM python:3.14-slim@sha256:930e1abba7c4e8f96ed93e8012c35d174d7732752731bbd5e8e757d7ec6f3966 AS runtime
RUN useradd --system --uid 10001 --no-create-home app
WORKDIR /app
COPY --from=build --chown=app:app /app /app
# PYTHONSAFEPATH keeps the working directory off sys.path, and the project isn't installed into
# the venv, so PYTHONPATH names /app explicitly: `python -m app.workers.connector` (the worker
# deployment's command) and alembic then import `app`; uvicorn already adds its app dir.
ENV PATH="/app/.venv/bin:$PATH" PYTHONSAFEPATH=1 PYTHONPATH=/app
USER app
EXPOSE 8000
# Keep-alive above the ALB's 60 s idle timeout; graceful shutdown inside the pod's grace period.
# Set FORWARDED_ALLOW_IPS to the load balancer's subnet range in the deployment.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--timeout-keep-alive", "75", "--timeout-graceful-shutdown", "20"]

# The media worker (python -m app.workers.media) inspects videos with ffprobe, which ships in the
# ffmpeg package; the API image does not need it. Build it with `--target worker`. The probe's
# version is recorded with every inspected video, and the worker refuses to start without it.
FROM runtime AS worker
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
USER app

# Last on purpose: a build without --target still produces the API image.
FROM runtime AS api
