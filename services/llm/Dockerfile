# syntax=docker/dockerfile:1
# Контекст сборки — корень репозитория (нужны uv.lock и libs/contracts).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# Слой зависимостей: меняется только вместе с uv.lock и pyproject.toml.
COPY pyproject.toml uv.lock ./
COPY libs/contracts/pyproject.toml libs/contracts/pyproject.toml
COPY services/backend/pyproject.toml services/backend/pyproject.toml
COPY services/llm/pyproject.toml services/llm/pyproject.toml
COPY services/mcp/pyproject.toml services/mcp/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package pptxgen-llm

# Локальные модели векторов (раздел 5.2): ColBERT всегда, dense — если считается локально
# (EMBEDDINGS_BASE_URL=local). Отдельная стадия: правки кода не перекачивают модели.
FROM deps AS models
ARG COLBERT_MODEL=lightonai/mLateOn
ARG DENSE_LOCAL_MODEL=
ARG HF_ENDPOINT=https://huggingface.co
COPY services/llm/docker/prefetch_models.py /tmp/prefetch_models.py
RUN HF_ENDPOINT="${HF_ENDPOINT}" /opt/venv/bin/python /tmp/prefetch_models.py \
        --cache /opt/fastembed --colbert "${COLBERT_MODEL}" --dense "${DENSE_LOCAL_MODEL}" \
    && rm -rf /opt/fastembed/tmp \
    && chmod -R a+rX /opt/fastembed

FROM deps AS build
# Код сервиса и общих контрактов.
COPY libs/contracts libs/contracts
COPY services/llm services/llm
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package pptxgen-llm

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
COPY --from=models /opt/fastembed /opt/fastembed
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FASTEMBED_CACHE=/opt/fastembed \
    HF_HUB_OFFLINE=1
WORKDIR /srv
USER 10001:10001
EXPOSE 8200
CMD ["uvicorn", "llm_service.main:app", "--host", "0.0.0.0", "--port", "8200", "--no-server-header"]
