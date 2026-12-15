# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS build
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

FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS runtime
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
