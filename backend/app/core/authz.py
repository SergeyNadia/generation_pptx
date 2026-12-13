"""Доступ к операциям mcp — ответ backend на вопрос mcp (схема 3.4).

mcp проверяет JWT llm и ключи файлов сам, но решение «разрешено ли действие» принимает
backend: у него данные о пользователях и задачах. POST /internal/authz/check (JWT mcp,
право authz) → AccessPolicy.decide.

Правила:
1. Владелец существует и активен (svc-* — пользователи режима B, если он включён; оценка —
   по праву eval, его даёт только прогон оценки в llm).
2. Ключи файлов — только свои; файл загрузки — только своей задачи.
3. Есть задача — она своя, в работе (queued, running), run_id совпадает с запуском задачи,
   а действие разрешено сценарием: генерации не нужен parse_document, правке — Retriever.
4. Задачи ещё нет (загрузка, до записи в базу) — только антивирус файлов этой загрузки.
5. check_prompt и put_eval_file — только с правом eval.
Ответ: allow/deny с причиной и срок жизни ответа (столько mcp может держать его в кэше).
"""

import uuid

from pptxgen_contracts.gateway_api import TOOL_ACTIONS, AuthzDecision, AuthzRequest

from app.core.ports import JobRecord, Repository

ACTIVE = frozenset({"queued", "running"})
_T = TOOL_ACTIONS
FINISH = frozenset({_T["render_preview"], _T["check_pptx"], _T["find_image"]})
GENERATE = FINISH | {_T["build_pptx"]}
DOCUMENTS = frozenset({_T["parse_document"], _T["index_chunks"], _T["search_chunks"]})
SCENARIO_ACTIONS: dict[str, frozenset[str]] = {
    "generate": GENERATE,
    "from_docs": GENERATE | DOCUMENTS,
    "rebuild": GENERATE | DOCUMENTS,
    "edit": FINISH | {_T["inspect_pptx"], _T["edit_pptx"]},
}
EVAL_ONLY = frozenset({_T["check_prompt"], _T["put_eval_file"]})
EVAL_OWNER = "eval"


class AccessPolicy:
    def __init__(self, repo: Repository, ttl_s: int = 30, service_owners: bool = False) -> None:
        self.repo = repo
        self.ttl_s = ttl_s
        self.service_owners = service_owners  # режим B включён (SERVICE_ACCESS_KEY)

    def allow(self, reason: str = "") -> AuthzDecision:
        return AuthzDecision(allow=True, reason=reason, ttl_s=self.ttl_s)

    def deny(self, reason: str) -> AuthzDecision:
        return AuthzDecision(allow=False, reason=reason, ttl_s=5)

    def decide(self, request: AuthzRequest) -> AuthzDecision:
        owner = request.owner_id
        problem = self._owner_problem(owner, request.eval)
        if problem:
            return self.deny(problem)
        problem = self._key_problem(request)
        if problem:
            return self.deny(problem)
        if request.action in EVAL_ONLY and not request.eval:
            return self.deny("действие только для оценки качества")
        if request.eval:
            return self.allow("оценка")  # право eval — только у прогона оценки в llm
        if request.job_id is None:
            return self.deny("операция вне задачи")
        job_id = _uuid(request.job_id)
        if job_id is None:
            return self.deny("неверный job_id")
        job = self.repo.get_job(owner, job_id)
        if job is None:
            return self._before_job(request)
        return self._for_job(request, job)

    def _owner_problem(self, owner: str, is_eval: bool) -> str:
        if is_eval and owner == EVAL_OWNER:
            return ""
        if owner.startswith("svc-"):
            return "" if self.service_owners else "режим сервиса выключен"
        user = self.repo.get_user_by_owner(owner)
        if user is None or not user.is_active:
            return "пользователь не найден или заблокирован"
        return ""

    @staticmethod
    def _key_problem(request: AuthzRequest) -> str:
        for key in request.keys:
            parts = key.split("/")
            if len(parts) < 3 or parts[1] != request.owner_id:
                return "файл другого владельца"
            if parts[0] == "uploads" and request.job_id and parts[2] != request.job_id:
                return "файл другой задачи"
        return ""

    def _before_job(self, request: AuthzRequest) -> AuthzDecision:
        """Загрузка: задача появится в базе только после антивируса (раздел 4.1)."""
        if request.action != TOOL_ACTIONS["scan_file"] or not request.keys:
            return self.deny("задача не найдена")
        prefix = f"uploads/{request.owner_id}/{request.job_id}/"
        if not all(k.startswith(prefix) for k in request.keys):
            return self.deny("файл не из этой загрузки")
        return self.allow("загрузка")

    def _for_job(self, request: AuthzRequest, job: JobRecord) -> AuthzDecision:
        if job.status not in ACTIVE:
            return self.deny(f"задача не выполняется (статус {job.status})")
        if job.run_id is not None and request.run_id != str(job.run_id):
            return self.deny("run_id не совпадает с запуском задачи")
        allowed = SCENARIO_ACTIONS.get(str(job.scenario), frozenset())
        if request.action not in allowed and request.action != TOOL_ACTIONS["scan_file"]:
            return self.deny(f"действие {request.action} не нужно сценарию {job.scenario}")
        return self.allow()


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None
