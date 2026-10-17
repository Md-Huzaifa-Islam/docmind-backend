from docmind.workers.celery_app import celery_app


@celery_app.task(name="docmind.ping")
def ping() -> str:
    return "pong"
