# syntax=docker/dockerfile:1
# Контекст сборки — корень репозитория (нужны uv.lock и libs/contracts).
# llm — Core Engine: LangGraph, Deep Agents, конвейер документов, Langfuse, оценка.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
# EVAL_FRAMEWORKS=true — RAGAS и DeepEval в отдельном venv /opt/evalvenv (прогон оценки в llm)
ARG EVAL_FRAMEWORKS=false
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# Слой зависимостей: меняется только вместе с uv.lock и pyproject.toml.
COPY pyproject.toml uv.lock ./
COPY libs/contracts/pyproject.toml libs/contracts/pyproject.toml
COPY backend/pyproject.toml backend/pyproject.toml
COPY llm/pyproject.toml llm/pyproject.toml
COPY models/pyproject.toml models/pyproject.toml
COPY mcp/pyproject.toml mcp/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package pptxgen-llm
COPY llm/requirements-eval.txt llm/requirements-eval.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$EVAL_FRAMEWORKS" = "true" ]; then \
        uv venv /opt/evalvenv && \
        uv pip install --python /opt/evalvenv/bin/python -r llm/requirements-eval.txt; \
    else mkdir -p /opt/evalvenv; fi
# Код сервиса и общих контрактов.
COPY libs/contracts libs/contracts
COPY llm llm
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package pptxgen-llm

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
COPY --from=build /opt/evalvenv /opt/evalvenv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /srv
USER 10001:10001
EXPOSE 8300
CMD ["uvicorn", "llm_engine.main:app", "--host", "0.0.0.0", "--port", "8300", "--no-server-header"]
