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


@celery_app.task(name="docmind.drive.sync")
def drive_sync(kb_id: str) -> str:
    from docmind.drive.service import sync_kb

    return str(sync_kb(uuid.UUID(kb_id)).get("status"))


@celery_app.task(name="docmind.drive.sync_all")
def drive_sync_all() -> int:
    from docmind.drive.service import sync_all

    return sync_all()


@celery_app.task(name="docmind.eval.run")
def run_eval(run_id: str) -> str:
    with session_scope() as db:
        run = execute_run(db, uuid.UUID(run_id))
        return run.status.value
