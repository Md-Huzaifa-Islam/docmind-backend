import uuid
from typing import Any

from docmind.db.session import session_scope
from docmind.eval.runner import execute_run
from docmind.ingestion.pipeline import run_step
from docmind.workers.celery_app import celery_app


@celery_app.task(name="docmind.ping")
def ping() -> str:
    return "pong"


def _step(name: str) -> Any:
    @celery_app.task(name=f"docmind.ingest.{name}")
    def task(doc_id: str, run_id: str) -> bool:
        return run_step(name, uuid.UUID(doc_id), uuid.UUID(run_id))

    return task


STEP_TASKS: dict[str, Any] = {name: _step(name) for name in ("parse", "clean", "chunk", "embed", "index")}


@celery_app.task(name="docmind.eval.run")
def run_eval(run_id: str) -> str:
    with session_scope() as db:
        run = execute_run(db, uuid.UUID(run_id))
        return run.status.value
