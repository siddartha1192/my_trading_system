FROM python:3.13-slim AS build
RUN pip install --no-cache-dir uv==0.11.32
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY trading ./trading
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim
# The folder of the sandbox's sockets. A new volume takes over its owner.
RUN useradd --system --uid 10001 --no-create-home app \
    && install -d -o app -m 700 /run/sandbox/tests /run/sandbox/live
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER app
