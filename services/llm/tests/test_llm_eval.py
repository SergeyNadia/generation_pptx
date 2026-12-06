"""Этап 11: оценки и датасеты через llm в Langfuse, защита от «своего» судьи, воспроизводимость."""

from llm_service.main import judge_family_conflict, model_family
from llm_service.roles import build_roles
from llm_service.settings import Settings
from pydantic import SecretStr
from test_llm_vectors_api import AUTH, RUN, make


def test_scores_go_to_tracer() -> None:
    h = make()
    body = {
        "scores": [
            {"name": "judge.rubric_v1.overall", "value": 0.8, "comment": "структура ясная"},
            {"name": "ragas.faithfulness", "value": 0.9},
        ],
        "run": RUN,
    }
    response = h.client.post("/v1/eval/scores", json=body, headers=AUTH)
    assert response.json() == {"count": 2}
    assert [(s.run_id, s.name, s.value) for s in h.tracer.scores] == [
        ("run-5", "judge.rubric_v1.overall", 0.8),
        ("run-5", "ragas.faithfulness", 0.9),
    ]


def test_score_validation() -> None:
    h = make()
    for bad in ({"name": "x", "value": 1.5}, {"name": "Имя с пробелом", "value": 0.5}):
        body = {"scores": [bad], "run": RUN}
        assert h.client.post("/v1/eval/scores", json=body, headers=AUTH).status_code == 422


def test_dataset_upload_is_idempotent_by_item_id() -> None:
    h = make()
    item = {"id": "s1-tea", "input": {"request": "чай"}, "expected_output": {"slides": 3}}
    for _ in range(2):
        body = {"name": "pptxgen-cases", "items": [item]}
        assert h.client.post("/v1/eval/datasets", json=body, headers=AUTH).json() == {"count": 1}
    assert len(h.tracer.datasets["pptxgen-cases"]) == 1


def test_eval_endpoints_need_service_token() -> None:
    h = make()
    assert h.client.post("/v1/eval/scores", json={}).status_code == 401


def roles(**models: str) -> dict:  # type: ignore[type-arg]
    settings = Settings(openrouter_api_key=SecretStr("k"), **models)
    return build_roles(settings)


def test_judge_from_same_family_is_rejected() -> None:
    same = roles(slide_writer_model="openai/gpt-x-mini", judge_model="openai/gpt-x")
    assert "семейства" in (judge_family_conflict(same) or "")
    other = roles(slide_writer_model="openai/gpt-x-mini", judge_model="anthropic/claude-x")
    assert judge_family_conflict(other) is None
    assert judge_family_conflict(roles(slide_writer_model="openai/x")) is None  # судья не задан
    assert model_family("Qwen/qwen3") == "qwen"


def test_judge_role_is_deterministic() -> None:
    assert roles(judge_model="anthropic/claude-x")["judge"].temperature == 0
