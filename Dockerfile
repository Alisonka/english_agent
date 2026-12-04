FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock file changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

COPY pyproject.toml uv.lock alembic.ini ./
COPY src ./src
COPY curriculum ./curriculum
COPY evals/datasets ./evals/datasets
COPY migrations ./migrations
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"

# Nothing at run time needs root. The one directory written under /app is the disk sitemap cache
# of command-line runs (CACHE_DIR); the heartbeat file lives in /tmp.
RUN useradd --system --uid 10001 --no-create-home --home-dir /app app \
    && mkdir -p /app/.cache \
    && chown app /app/.cache
USER app

CMD ["python", "-m", "english_agent.bot"]
