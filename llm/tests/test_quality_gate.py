"""Этап 6: Quality Gate на наборе плохих документов и определение языка."""

import pytest
from llm_engine.core.language import detect_language
from llm_engine.core.quality import (
    QualityConfig,
    Verdict,
    check,
    document_text,
    fingerprint,
    jaccard,
)
from pptxgen_contracts.parsed import ParsedElement, ParsedElements

RU = (
    "Выручка компании за 2025 год выросла на двенадцать процентов благодаря росту продаж "
    "в регионах и запуску новых продуктов. Чистая прибыль снизилась из-за расходов на логистику."
)
EN = (
    "The revenue of the company grew by twelve percent in 2025 thanks to the growth of sales "
    "in the regions and the launch of new products. Net profit fell because of logistics costs."
)
DE = (
    "Der Umsatz des Unternehmens stieg im Jahr 2025 um zwölf Prozent dank des Wachstums der "
    "Verkäufe in den Regionen und der Einführung neuer Produkte. Der Nettogewinn sank."
)
UK = "Виручка компанії зросла на дванадцять відсотків завдяки зростанню продажів у регіонах їх."
OK = {"status": "ok", "kind": "docx"}
CONFIG = QualityConfig(min_text_chars=100)


def elements(*texts: str) -> ParsedElements:
    return ParsedElements(
        document_id="d", elements=[ParsedElement(type="text", text=t) for t in texts]
    )


def test_language_detection() -> None:
    assert detect_language(RU) == "ru"
    assert detect_language(EN) == "en"
    assert detect_language(DE) == "other"
    assert detect_language(UK) == "other"
    assert detect_language("12 34 56") == "unknown"
    assert (
        detect_language("这是一个关于公司收入增长的中文句子，用于测试语言检测功能是否正常工作")
        == "other"
    )


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"status": "rejected", "reason": "encrypted"}, "encrypted"),
        ({"status": "rejected", "reason": "broken"}, "broken"),
        ({"status": "rejected", "reason": "empty"}, "empty"),
        ({"status": "rejected", "reason": "too_many_pages"}, "too_many_pages"),
        ({"status": "failed", "reason": "parse_failed"}, "parse_failed"),
    ],
)
def test_rejections_from_parser(answer: dict[str, str], reason: str) -> None:
    verdict = check(answer, None, [], CONFIG)
    assert verdict == Verdict(False, reason)
    assert verdict.message


def test_ok_answer_without_elements_is_parse_failure() -> None:
    assert check(OK, None, [], CONFIG).reason == "parse_failed"


def test_scan_without_text_and_empty_document() -> None:
    assert check({"status": "ok", "kind": "pdf"}, elements("  "), [], CONFIG).reason == "no_text"
    assert check({"status": "ok", "kind": "png"}, elements("3"), [], CONFIG).reason == "no_text"
    assert check(OK, elements("Короткая строка"), [], CONFIG).reason == "empty"


def test_wrong_language() -> None:
    verdict = check(OK, elements(DE), [], CONFIG)
    assert (verdict.accepted, verdict.reason, verdict.language) == (False, "language", "other")


def test_accepted_documents_and_languages() -> None:
    ru, en = check(OK, elements(RU), [], CONFIG), check(OK, elements(EN), [], CONFIG)
    assert (ru.accepted, ru.language) == (True, "ru")
    assert (en.accepted, en.language) == (True, "en")
    assert ru.fingerprint


def test_numeric_table_document_is_not_rejected_for_language() -> None:
    table = ParsedElement(
        type="table", rows=[["2023", "2024", "2025"]] + [[str(i)] * 3 for i in range(40)]
    )
    verdict = check(OK, ParsedElements(document_id="d", elements=[table]), [], CONFIG)
    assert verdict.accepted
    assert verdict.language == "unknown"


def test_duplicate_including_other_format() -> None:
    first = check(OK, elements(RU, EN), [], CONFIG)
    # тот же документ в другом формате: другая разбивка на элементы, лишний пробел и колонтитул
    same = elements(RU.replace(". ", ".  "), EN, "стр. 1")
    assert check({"status": "ok", "kind": "pdf"}, same, [first.fingerprint], CONFIG).reason == (
        "duplicate"
    )
    different = elements(RU.replace("логистику", "маркетинг и рекламу в интернете"))
    assert check(OK, different, [], CONFIG).accepted
    assert jaccard(first.fingerprint, fingerprint(document_text(different))) < 0.9


def test_document_text_includes_tables() -> None:
    table = ParsedElement(type="table", rows=[["Год", "Выручка"], ["2025", "12"]])
    assert "Выручка" in document_text(ParsedElements(document_id="d", elements=[table]))
