"""Этап 3: маскирование перед Langfuse и адаптер Langfuse SDK (без сети: OTEL в память)."""

import json
from decimal import Decimal

import pytest
from llm_service.tracing import LangfuseTracer, TraceEvent
from pptxgen_contracts.masking import mask_payload, mask_text


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("пишите ivan.petrov+work@mail.example.ru", "пишите <EMAIL>"),
        ("тел +7 (912) 345-67-89", "тел <PHONE>"),
        ("звоните 8 912 345 67 89", "звоните <PHONE>"),
        ("карта 4111 1111 1111 1111", "карта <CARD>"),
        ("СНИЛС 112-233-445 95", "СНИЛС <SNILS>"),
        ("паспорт 4510 123456", "паспорт <PASSPORT>"),
        ("ИНН 7707083893", "ИНН <INN>"),
        ("ключ sk-or-v1-0123456789abcdef0123", "ключ <API_KEY>"),
        ("langfuse sk-lf-0123456789abcdef0123", "langfuse <API_KEY>"),
        ("Authorization: Bearer abcdefghijklmnop123", "Authorization: Bearer <TOKEN>"),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlLXZhbHVl", "jwt <JWT>"),
    ],
)
def test_sensitive_data_masked(raw: str, masked: str) -> None:
    assert mask_text(raw) == masked


@pytest.mark.parametrize(
    "text",
    [
        "Выручка выросла на 12% в 2026 году",
        "План на Q3: 15 000 клиентов",
        "Слайд 3 из 20",
        "Версия 1.20.3",
    ],
)
def test_ordinary_slide_text_untouched(text: str) -> None:
    assert mask_text(text) == text


def test_mask_payload_recursive() -> None:
    data = {"messages": [{"role": "user", "content": "почта a@b.ru"}], "n": 5, "t": ("x@y.io",)}
    assert mask_payload(data) == {
        "messages": [{"role": "user", "content": "почта <EMAIL>"}],
        "n": 5,
        "t": ["<EMAIL>"],
    }


def test_langfuse_tracer_exports_masked_spans() -> None:
    """Настоящий Langfuse SDK 5.x, но экспорт OTEL — в память: проверяем, что уходит наружу."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    tracer = LangfuseTracer(
        "pk-lf-test", "sk-lf-test", "http://127.0.0.1:9", span_exporter=exporter, flush_at=1
    )
    tracer.record(
        TraceEvent(
            run_id="run-42",
            owner_id="alice",
            step="slide-3",
            name="slide-writer:slide-3",
            kind="generation",
            model="provider/model",
            input=[{"role": "user", "content": "мой телефон +7 912 345 67 89, почта a@b.ru"}],
            output={"content": "ok"},
            tokens_in=10,
            tokens_out=5,
            cost_usd=Decimal("0.001"),
        )
    )
    tracer.record(
        TraceEvent("run-42", "alice", "gate", "tool:scan_file", "tool", "", {"key": "k"}, {"v": 1})
    )
    tracer.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 2
    exported = json.dumps(
        [dict(s.attributes or {}) for s in spans], ensure_ascii=False, default=str
    )
    assert "a@b.ru" not in exported
    assert "345 67 89" not in exported
    assert "<EMAIL>" in exported
    assert spans[0].context.trace_id == spans[1].context.trace_id  # один трейс на run_id
