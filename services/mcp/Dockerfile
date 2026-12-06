# syntax=docker/dockerfile:1
# Контекст сборки — корень репозитория (нужны uv.lock и libs/contracts).
# В образе: MCP-сервер, ClamAV (clamd + базы на момент сборки), LibreOffice для превью,
# Docling с OCR Tesseract (rus, eng) и моделями layout/tableformer, скачанными при сборке.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY libs/contracts/pyproject.toml libs/contracts/pyproject.toml
COPY services/backend/pyproject.toml services/backend/pyproject.toml
COPY services/llm/pyproject.toml services/llm/pyproject.toml
COPY services/mcp/pyproject.toml services/mcp/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package pptxgen-mcp
COPY libs/contracts libs/contracts
COPY services/mcp services/mcp
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package pptxgen-mcp
# Docling: PyTorch — CPU-сборка (без CUDA образ меньше на несколько ГБ), остальное —
# закреплённый список, согласованный с uv.lock. Оба шага без разрешения зависимостей.
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ARG TORCH_VERSION=2.15.0
ARG TORCHVISION_VERSION=0.29.2
COPY services/mcp/requirements-docling.txt /tmp/requirements-docling.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python --no-deps --index-url "${TORCH_INDEX}" \
       "torch==${TORCH_VERSION}" "torchvision==${TORCHVISION_VERSION}" \
    && uv pip install --python /opt/venv/bin/python --no-deps -r /tmp/requirements-docling.txt \
    && uv pip check --python /opt/venv/bin/python

FROM ${PYTHON_IMAGE} AS runtime
# Зеркало баз ClamAV, если database.clamav.net недоступен (например, https://mirror.example/clamav).
ARG CLAMAV_MIRROR=""
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       clamav clamav-daemon clamav-freshclam \
       libreoffice-impress libreoffice-core \
       tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
       fonts-dejavu-core fonts-liberation2 fonts-crosextra-carlito fonts-crosextra-caladea \
    && rm -rf /var/lib/apt/lists/*
RUN if [ -n "$CLAMAV_MIRROR" ]; then \
        sed -i "s|^DatabaseMirror .*|DatabaseMirror ${CLAMAV_MIRROR}|" /etc/clamav/freshclam.conf; \
    fi \
    && (freshclam --stdout --foreground || echo "ВНИМАНИЕ: базы ClamAV не загружены") \
    && chmod -R a+rX /var/lib/clamav
COPY services/mcp/docker/clamd.conf /etc/clamav/clamd.conf
COPY services/mcp/docker/entrypoint.sh /usr/local/bin/mcp-entrypoint.sh
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# Модели Docling — при сборке; в работе контейнер их не скачивает (HF_HUB_OFFLINE в воркере).
# Зеркало HuggingFace, если huggingface.co недоступен: --build-arg HF_ENDPOINT=https://…
ARG HF_ENDPOINT=https://huggingface.co
RUN HF_ENDPOINT="${HF_ENDPOINT}" docling-tools models download layout tableformer \
       -o /opt/docling-models \
    && chmod -R a+rX /opt/docling-models
WORKDIR /srv
# В compose контейнер запускается read_only, с tmpfs /tmp, без capabilities, с init (tini).
USER 10001:10001
EXPOSE 8100
ENTRYPOINT ["/bin/sh", "/usr/local/bin/mcp-entrypoint.sh"]
