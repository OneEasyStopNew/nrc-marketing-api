# syntax=docker/dockerfile:1
# Evaluation tooling only (NRC-9): ffmpeg and espeak-ng for scripts/video_eval_fixtures.py. Not
# deployed. Build and run commands are in the header of that script.
FROM ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 AS uv

FROM python:3.14-slim@sha256:930e1abba7c4e8f96ed93e8012c35d174d7732752731bbd5e8e757d7ec6f3966
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg espeak-ng fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /deps
COPY pyproject.toml uv.lock .python-version ./
# Runtime dependencies only (Pillow, pydantic); the code is mounted at run time.
RUN uv sync --locked --no-dev --no-install-project
ENV PATH="/opt/venv/bin:$PATH"
