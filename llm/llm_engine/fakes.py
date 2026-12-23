"""FakeServices — детерминированные models и mcp без сети (юнит-тесты llm и оценка в режиме fake).

Модели: ответ по JSON Schema запроса (минимальный валидный экземпляр, число слайдов — из
текста запроса), судья ставит 4 из 5, векторы — хэши «основ» слов. Инструменты mcp: файлы и
презентации живут в памяти; .pptx не собирается — колода хранится как список слайдов (заголовок,
тексты, заметки). Качество это не измеряет: это проверка конвейера Core Engine.
"""

import base64
import hashlib
import html
import json
import math
import re
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pptxgen_contracts.engine_api import UsageOut
from pptxgen_contracts.fake_schema import Hints, instance
from pptxgen_contracts.gateway_api import EVAL_FILE_TYPES, SearchHit
from pptxgen_contracts.models_api import (
    ChatResponse,
    EncodeResponse,
    SparseVector,
    Usage,
    VectorKind,
)
from pptxgen_contracts.parsed import ParsedElement, ParsedElements
from pptxgen_contracts.slides import EditPlan, SlideSpec
from pptxgen_contracts.storage_keys import owner_of, validate_key
from pptxgen_contracts.vectors import encode_matrix

from llm_engine.ports import RunContext, ServiceError

# тестовая сигнатура EICAR — в base64, чтобы антивирус не удалил исходник
EICAR = base64.b64decode(
    "WDVPIVAlQEFQWzRcUFpYNTQoUF4pN0NDKTd9JEVJQ0FSLVNUQU5EQVJELUFOVElWSVJVUy1URVNULUZJTEUhJEgrSCo="
)
FAKE_DIM = 64
_WORD = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_CRITERIA = re.compile(r"^- ([a-z_]+):", re.MULTILINE)
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def stems(text: str) -> set[str]:
    return {w.lower().replace("ё", "е")[:5] for w in _WORD.findall(text) if len(w) > 2}


def fake_dense(text: str, dim: int = FAKE_DIM) -> list[float]:
    values = [0.0] * dim
    for stem in stems(text) or {"∅"}:
        digest = hashlib.blake2b(stem.encode(), digest_size=4).digest()
        values[int.from_bytes(digest, "little") % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


def fake_sparse(text: str) -> SparseVector:
    indices = sorted(
        {int.from_bytes(hashlib.blake2b(s.encode(), digest_size=4).digest(), "little")
         for s in stems(text)}
    )  # fmt: skip
    return SparseVector(indices=indices, values=[1.0] * len(indices))


@dataclass
class FakeServices:
    """Реализация порта Services в памяти; calls — журнал вызовов (шаг, что, аргументы)."""

    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    decks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    points: dict[tuple[str, str], dict[str, dict[str, Any]]] = field(default_factory=dict)
    replies: dict[str, list[str]] = field(default_factory=dict)  # шаг → готовые ответы модели
    tool_errors: dict[str, ServiceError] = field(default_factory=dict)
    max_slides: int = 20
    cost_per_call: Decimal = Decimal(0)
    spent: dict[str, Decimal] = field(default_factory=dict)

    # ---------------------------------------------------------------- модели

    def chat(
        self,
        ctx: RunContext,
        role: str,
        messages: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
        schema_name: str = "response",
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        prompt: dict[str, Any] | None = None,
    ) -> ChatResponse:
        self.calls.append((ctx.step, f"chat:{role}", {"messages": messages, "prompt": prompt}))
        self._spend(ctx)
        scripted = self.replies.get(ctx.step) or self.replies.get(role)
        if scripted:
            return self._answer(scripted.pop(0), role)
        if role == "judge":
            text = " ".join(str(m.get("content", "")) for m in messages)
            names = _CRITERIA.findall(text) or ["relevance", "structure", "clarity"]
            verdict = {"criteria": [{"name": n, "score": 4, "reason": "fake"} for n in names]}
            return self._answer(json.dumps(verdict), role)
        if ctx.step.startswith("autofix:propose"):
            return self._answer(json.dumps(_fix_candidate(messages), ensure_ascii=False), role)
        if ctx.step.startswith("edit:plan"):
            plan = {"operations": [{"op": "set_notes", "slide": 1, "notes": "Заметки (fake)"}]}
            return self._answer(json.dumps(plan), role)
        if response_schema is None:
            return self._answer(f"[fake:{role}]", role)
        request = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        content = json.dumps(instance(response_schema, Hints(request)), ensure_ascii=False)
        return self._answer(content, role)

    def _spend(self, ctx: RunContext) -> None:
        from llm_engine.ports import BudgetExceededError

        key = str(ctx.run_id)
        if self.spent.get(key, Decimal(0)) >= ctx.budget_usd and self.cost_per_call > 0:
            raise BudgetExceededError(f"бюджет запуска {ctx.budget_usd} USD исчерпан")
        self.spent[key] = self.spent.get(key, Decimal(0)) + self.cost_per_call

    def _answer(self, content: str, role: str) -> ChatResponse:
        return ChatResponse(
            content=content,
            model=f"fake/{role}",
            usage=Usage(tokens_in=10, tokens_out=5, cost_usd=self.cost_per_call),
        )

    def count_tokens(self, ctx: RunContext, role: str, texts: list[str]) -> list[int]:
        return [max(1, len(text) // 3) if text else 0 for text in texts]

    def encode(
        self, ctx: RunContext, texts: list[str], mode: str, kinds: list[VectorKind]
    ) -> EncodeResponse:
        self.calls.append((ctx.step, "encode", {"count": len(texts), "mode": mode, "kinds": kinds}))
        return EncodeResponse(
            dense=[fake_dense(t) for t in texts] if "dense" in kinds else None,
            sparse=[fake_sparse(t) for t in texts] if "sparse" in kinds else None,
            colbert=[encode_matrix([fake_dense(t)[:8]]) for t in texts]
            if "colbert" in kinds
            else None,
            model="fake/embeddings",
        )

    def usage(self, ctx: RunContext) -> UsageOut:
        return UsageOut(cost_usd=self.spent.get(str(ctx.run_id), Decimal(0)))

    def finish(self, ctx: RunContext) -> UsageOut:
        return self.usage(ctx)

    # ---------------------------------------------------------------- инструменты mcp

    def call_tool(self, ctx: RunContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((ctx.step, name, arguments))
        if name in self.tool_errors:
            raise self.tool_errors[name]
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            raise ServiceError("tool_error", f"нет инструмента {name}")
        result: dict[str, Any] = handler(ctx, **arguments)
        return result

    def _own(self, ctx: RunContext, key: str, sections: tuple[str, ...]) -> str:
        try:
            validate_key(key, sections)
        except ValueError as error:
            raise ServiceError("forbidden", f"ключ отклонён: {error}") from error
        if owner_of(key) != ctx.owner_id:
            raise ServiceError("forbidden", "ключ файла принадлежит другому владельцу")
        return key

    def _tool_put_eval_file(self, ctx: RunContext, name: str, data_b64: str) -> dict[str, Any]:
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        if ext not in EVAL_FILE_TYPES:  # как mcp: исполняемые и прочие файлы не принимаются
            raise ServiceError("tool_error", f"ValueError: тип файла {ext!r} не поддерживается")
        key = f"uploads/{ctx.owner_id}/{ctx.job_id}/{uuid.uuid4().hex}{ext}"
        self.files[key] = base64.b64decode(data_b64)
        return {"key": key}

    def _tool_scan_file(self, ctx: RunContext, key: str) -> dict[str, Any]:
        data = self.files[self._own(ctx, key, ("uploads",))]
        if EICAR in data:
            return {"verdict": "infected", "signature": "Eicar-Test-Signature", "engine": "fake"}
        return {"verdict": "clean", "signature": None, "engine": "fake"}

    def _tool_parse_document(self, ctx: RunContext, key: str, document_id: str) -> dict[str, Any]:
        """Текст файла без тегов, абзацы по пустым строкам — как элементы."""
        raw = self.files[self._own(ctx, key, ("uploads",))].decode("utf-8", errors="ignore")
        text = raw.removeprefix("%PDF-1.7")
        if key.endswith((".html", ".htm")):
            text = re.sub(r"<[^>]+>", "\n", text)
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if not paragraphs:
            return {"status": "rejected", "reason": "empty"}
        elements = ParsedElements(
            document_id=document_id,
            elements=[
                ParsedElement(type="text", text=p, headings=["Документ"]) for p in paragraphs
            ],
        )
        return {
            "status": "ok",
            "kind": key.rsplit(".", 1)[-1],
            "stats": {"text_chars": sum(len(p) for p in paragraphs)},
            "parsed_key": f"parsed/{ctx.owner_id}/{document_id}.json",
            "elements": elements.model_dump(mode="json"),
        }

    def _tool_find_image(
        self, ctx: RunContext, query: str, exclude: list[str] | None = None
    ) -> dict[str, Any]:
        skip = set(exclude or [])
        attempt = 0
        while True:  # как банк: следующий кандидат, если картинка уже на другом слайде
            digest = hashlib.sha256(f"{query}:{attempt}".encode()).hexdigest()[:32]
            key = f"images/{ctx.owner_id}/{digest}.png"
            if key not in skip:
                break
            attempt += 1
        self.files[key] = b"\x89PNG fake"
        return {"key": key, "media_type": "image/png", "width": 1, "height": 1}

    def _tool_build_pptx(
        self,
        ctx: RunContext,
        key: str,
        title: str,
        slides: list[dict[str, Any]],
        expected_slides: int | None = None,
    ) -> dict[str, Any]:
        self._own(ctx, key, ("versions",))
        specs = [SlideSpec.model_validate(item["spec"]) for item in slides]
        problems = []
        if len(specs) > self.max_slides:
            problems.append(f"слайдов {len(specs)}, допустимо не больше {self.max_slides}")
        if expected_slides is not None and len(specs) != expected_slides:
            problems.append(f"слайдов {len(specs)}, а в плане {expected_slides}")
        if problems:
            raise ServiceError("checks_failed", "; ".join(problems))
        self.decks[key] = [
            {"title": s.title, "texts": [b.text for b in s.bullets], "notes": s.notes}
            for s in specs
        ]
        return {"key": key, "slide_count": len(specs), "warnings": []}

    def _deck(self, key: str) -> list[dict[str, Any]]:
        if key in self.decks:
            return self.decks[key]
        if key in self.files:  # загруженный .pptx: в фейке — три слайда
            return [
                {"title": f"Слайд {n}", "texts": [f"Текст {n}"], "notes": ""} for n in range(1, 4)
            ]
        raise ServiceError("tool_error", f"StorageError: нет объекта {key}")

    def _tool_inspect_pptx(
        self, ctx: RunContext, source_key: str, copy_to: str | None = None
    ) -> dict[str, Any]:
        self._own(ctx, source_key, ("uploads", "versions"))
        deck = [dict(s) for s in self._deck(source_key)]
        key = source_key
        if copy_to:
            key = self._own(ctx, copy_to, ("versions",))
            self.decks[key] = deck
        return {
            "key": key,
            "slide_count": len(deck),
            "slide_hashes": [_digest(s) for s in deck],
            "structure": [
                {
                    "slide": n,
                    "shapes": [{"name": "Title 1", "text": s["title"]}],
                    "notes": s["notes"],
                }
                for n, s in enumerate(deck, start=1)
            ],
            "removed_links": 0,
        }

    def _tool_edit_pptx(
        self,
        ctx: RunContext,
        source_key: str,
        plan: dict[str, Any],
        target_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self._own(ctx, source_key, ("versions",))
        deck = [dict(s) for s in self._deck(source_key)]
        parsed = EditPlan.model_validate(plan)
        problems = parsed.index_problems(len(deck))
        if dry_run:
            return {"ok": not problems, "error": "; ".join(problems)}
        if problems:
            raise ServiceError("edit_failed", "; ".join(problems))
        for op in parsed.operations:
            if op.op == "set_notes":
                deck[op.slide - 1]["notes"] = op.notes
            elif op.op == "replace_text":
                slide = deck[op.slide - 1]
                if not op.find:  # весь текст фигуры: в фейке — основной текст слайда
                    slide["texts"] = op.replace.split("\n")
                else:
                    slide["title"] = slide["title"].replace(op.find, op.replace)
                    slide["texts"] = [t.replace(op.find, op.replace) for t in slide["texts"]]
            elif op.op == "delete_slide":
                deck.pop(op.slide - 1)
            elif op.op == "add_slide":
                deck.insert(
                    op.after,
                    {"title": op.spec.title, "texts": [b.text for b in op.spec.bullets],
                     "notes": op.spec.notes},
                )  # fmt: skip
        assert target_key is not None  # noqa: S101 — fake
        self.decks[self._own(ctx, target_key, ("versions",))] = deck
        return {
            "key": target_key,
            "slide_count": len(deck),
            "slide_hashes": [_digest(s) for s in deck],
            "operations": [op.model_dump(mode="json") for op in parsed.operations],
            "warnings": [],
        }

    def _tool_render_preview(
        self, ctx: RunContext, key: str, width_px: int = 1280
    ) -> dict[str, Any]:
        self._own(ctx, key, ("versions",))
        parts = key.split("/")
        version = parts[-1].rsplit(".", 1)[0]
        keys = [
            f"previews/{parts[1]}/{version}/{n:03d}.png" for n in range(1, len(self._deck(key)) + 1)
        ]
        for preview in keys:
            self.files[preview] = b"\x89PNG fake"
        return {"keys": keys, "slides": len(keys)}

    def _tool_check_pptx(
        self, ctx: RunContext, key: str, previews: list[str] | None = None
    ) -> dict[str, Any]:
        deck = self._deck(self._own(ctx, key, ("versions",)))
        warnings = []
        if not previews:
            warnings.append("превью не построены")
        elif len(previews) != len(deck):
            warnings.append(f"превью: {len(previews)} PNG на {len(deck)} слайдов")
        return {"warnings": warnings}

    def _tool_index_chunks(
        self,
        ctx: RunContext,
        points: list[dict[str, Any]],
        replace_documents: bool = False,
        keep_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        documents = set()
        for point in points:
            store = self.points.setdefault((ctx.owner_id, point["job_id"]), {})
            store[point["chunk_id"]] = point
            documents.add((point["job_id"], point["document_id"]))
        deleted = 0
        if replace_documents:
            keep = set(keep_ids) if keep_ids is not None else {p["chunk_id"] for p in points}
            for job_id, document_id in documents:
                store = self.points.get((ctx.owner_id, job_id), {})
                stale = [
                    k for k, v in store.items() if v["document_id"] == document_id and k not in keep
                ]
                for chunk_id in stale:
                    del store[chunk_id]
                deleted += len(stale)
        return {"indexed": len(points), "deleted": deleted}

    def _tool_search_chunks(
        self,
        ctx: RunContext,
        job_id: str,
        vectors: dict[str, Any],
        top_k: int = 20,
        prefetch_k: int = 50,
        strategy: str = "hybrid_colbert",
    ) -> dict[str, Any]:
        query = vectors.get("dense")
        hits = []
        for point in self.points.get((ctx.owner_id, job_id), {}).values():
            score = sum(a * b for a, b in zip(query or [], point["dense"], strict=False))
            if score > 0:
                hits.append(
                    SearchHit(
                        chunk_id=point["chunk_id"],
                        score=round(score, 6),
                        document_id=point["document_id"],
                        text=point["text"],
                        source=point.get("source", ""),
                        headings=point.get("headings", []),
                        pages=point.get("pages", []),
                        tokens=point.get("tokens", 0),
                    )
                )
        hits.sort(key=lambda h: (-h.score, h.chunk_id))
        return {
            "results": [h.model_dump() for h in hits[:top_k]],
            "strategy": strategy,
            "cached": False,
        }

    def _tool_check_prompt(
        self, ctx: RunContext, original: str, candidate: str, invariants: list[str] | None = None
    ) -> dict[str, Any]:
        problems = []
        if set(PLACEHOLDER.findall(original)) != set(PLACEHOLDER.findall(candidate)):
            problems.append("переменные изменились")
        missing = [p for p in invariants or [] if p not in candidate]
        if missing:
            problems.append(f"потеряны защитные фразы: {missing}")
        if candidate.strip() == original.strip():
            problems.append("кандидат совпадает с текущей версией")
        return {"ok": not problems, "problems": problems}


FIX_NOTE = "\nПроверь каждый тезис: он короткий и опирается на данные."


def _fix_candidate(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Кандидат автоисправления: тот же текст и уточнение в конце (переменные и инварианты
    целы), чтобы проверка check_prompt проходила и конвейер шёл до сравнения метрик."""
    user = str(messages[-1].get("content", ""))
    found = re.search(r"<prompt>(.*?)</prompt>", user, re.DOTALL)
    original = html.unescape(found.group(1)) if found else ""
    return {"prompt": original + FIX_NOTE, "rationale": "fake"}


def _digest(slide: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(slide, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def eicar_bytes() -> bytes:
    return EICAR
