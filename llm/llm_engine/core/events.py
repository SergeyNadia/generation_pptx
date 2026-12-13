"""События задачи для backend (поток NDJSON ответа POST /v1/jobs): этапы и документы."""

from collections.abc import Callable
from dataclasses import dataclass, field

from pptxgen_contracts.engine_api import DocumentUpdate, JobEvent


@dataclass
class JobEvents:
    sink: Callable[[JobEvent], None] = field(default=lambda _: None)

    def stage(self, name: str) -> None:
        self.sink(JobEvent(type="status", stage=name))

    def document(self, update: DocumentUpdate) -> None:
        self.sink(JobEvent(type="document", document=update))
