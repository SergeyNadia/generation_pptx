"""Режим LLM_PROVIDER_MODE=fake: детерминированный ответ, валидный по JSON Schema запроса.

Генератор строит минимальный экземпляр схемы: только обязательные поля, первые варианты
anyOf/oneOf/enum, границы minItems/minLength/minimum. Для массива slides берётся число
слайдов из запроса пользователя («… на 5 слайдов»), не больше maxItems.
"""

import html
import re
from typing import Any

MAX_DEPTH = 12
_SLIDES_REQUEST = re.compile(r"(\d{1,2})[\s-]*(?:слайд|slide)", re.IGNORECASE)


class Hints:
    def __init__(self, request_text: str) -> None:
        # backend оборачивает запрос пользователя в <request>…</request> рядом с другими
        # тегами-данными: для fake-заголовка берётся только сам запрос, без разметки
        found = re.search(r"<request>(.*?)</request>", request_text, re.S)
        text = found.group(1) if found else request_text
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        self.request_text = " ".join(text.split())
        match = _SLIDES_REQUEST.search(request_text)
        self.slides = int(match.group(1)) if match else None

    def string(self, name: str, index: int) -> str:
        if name == "title" and self.request_text and index == 1:
            return self.request_text[:60]
        label = name.replace("_", " ") or "text"
        return f"{label} {index}"


def instance(schema: dict[str, Any], hints: Hints | None = None) -> Any:
    return _Builder(schema, hints or Hints("")).build(schema, "value", 1, 0)


class _Builder:
    def __init__(self, root: dict[str, Any], hints: Hints) -> None:
        self.root = root
        self.hints = hints

    def resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        seen = 0
        while "$ref" in schema and seen < MAX_DEPTH:
            path = schema["$ref"].removeprefix("#/").split("/")
            target: Any = self.root
            for part in path:
                target = target[part]
            schema = target
            seen += 1
        return schema

    def build(self, schema: dict[str, Any], name: str, index: int, depth: int) -> Any:
        if depth > MAX_DEPTH:
            return None
        schema = self.resolve(schema)
        if "const" in schema:
            return schema["const"]
        if "enum" in schema:
            return schema["enum"][0]
        for key in ("anyOf", "oneOf"):
            if key in schema:
                options = [self.resolve(o) for o in schema[key]]
                chosen = next((o for o in options if o.get("type") != "null"), options[0])
                return self.build(chosen, name, index, depth + 1)
        if "allOf" in schema:
            merged: dict[str, Any] = {}
            for part in schema["allOf"]:
                merged.update(self.resolve(part))
            return self.build(merged, name, index, depth + 1)

        kind = schema.get("type")
        if isinstance(kind, list):
            kind = next((k for k in kind if k != "null"), "null")
        if kind == "object" or (kind is None and "properties" in schema):
            properties = schema.get("properties", {})
            return {
                prop: self.build(properties.get(prop, {}), prop, 1, depth + 1)
                for prop in schema.get("required", [])
            }
        if kind == "array":
            count = max(int(schema.get("minItems", 0)), 1)
            if name == "slides" and self.hints.slides:
                count = max(count, self.hints.slides)
            if name == "bullets":  # промпт slide-writer просит 3–6 тезисов
                count = max(count, 3)
            count = min(count, int(schema.get("maxItems", count)))
            item_schema = schema.get("items", {})
            return [self.build(item_schema, name, i + 1, depth + 1) for i in range(count)]
        if kind == "string":
            text = self.hints.string(name, index)
            min_length = int(schema.get("minLength", 0))
            max_length = int(schema.get("maxLength", 10_000))
            return text.ljust(min_length, "x")[:max_length]
        if kind in ("integer", "number"):
            value: float = 1
            if "minimum" in schema:
                value = max(value, schema["minimum"])
            if "exclusiveMinimum" in schema:
                value = max(value, schema["exclusiveMinimum"] + 1)
            if "maximum" in schema:
                value = min(value, schema["maximum"])
            return int(value) if kind == "integer" else float(value)
        if kind == "boolean":
            return False
        if kind == "null":
            return None
        return "value"
