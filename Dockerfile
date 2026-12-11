FROM python:3.12.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

FROM base AS domain
COPY nimbus /app/nimbus
COPY data/service_state.json /app/data/service_state.json
CMD ["python", "-m", "nimbus.domain"]

FROM base AS agent
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /app/
RUN uv sync --locked --no-dev
ENV PATH="/app/.venv/bin:$PATH"
COPY nimbus /app/nimbus
COPY configs /app/configs
COPY prompts /app/prompts
COPY db /app/db
COPY tools /app/tools
COPY data /app/data
CMD ["python", "-m", "nimbus.server"]
