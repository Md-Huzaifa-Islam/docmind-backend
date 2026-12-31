from celery import Celery
from celery.signals import after_setup_logger, worker_ready, worker_shutdown

from docmind.core.config import get_settings
from docmind.core.logging import configure_logging

settings = get_settings()

celery_app = Celery("docmind", broker=settings.redis_url, backend=None, include=["docmind.workers.tasks"])
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="docmind",
    task_always_eager=settings.celery_always_eager,
    task_eager_propagates=False,
    broker_connection_retry_on_startup=True,
    worker_hijack_root_logger=False,
    # Google Drive folders are re-synced on a timer (the worker runs with --beat).
    beat_schedule={
        "drive-sync-all": {"task": "docmind.drive.sync_all", "schedule": settings.drive_sync_minutes * 60.0},
    },
    beat_schedule_filename="/tmp/docmind-celerybeat-schedule",
)

HEARTBEAT_FILE = "/tmp/docmind-worker-ready"


@after_setup_logger.connect
def _logging(**_: object) -> None:
    configure_logging(settings.log_level)


@worker_ready.connect
def _ready(**_: object) -> None:
    # The container healthcheck looks for this file (the worker exposes no HTTP port).
    with open(HEARTBEAT_FILE, "w") as f:
        f.write("ok")


@worker_shutdown.connect
def _shutdown(**_: object) -> None:
    import contextlib
    import os

    with contextlib.suppress(FileNotFoundError):
        os.remove(HEARTBEAT_FILE)
