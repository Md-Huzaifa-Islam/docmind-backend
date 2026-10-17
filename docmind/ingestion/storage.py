"""Uploaded files live on a volume shared by the API and the worker
(`STORAGE_DIR/<kb>/<document>/<file>`)."""

import re
import shutil
import uuid
from pathlib import Path

from docmind.core.config import get_settings


def safe_name(filename: str) -> str:
    name = Path(filename).name
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .") or "file"
    return name[:150]


def document_dir(kb_id: uuid.UUID, doc_id: uuid.UUID) -> Path:
    return Path(get_settings().storage_dir) / str(kb_id) / str(doc_id)


def save(kb_id: uuid.UUID, doc_id: uuid.UUID, filename: str, data: bytes) -> str:
    d = document_dir(kb_id, doc_id)
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)
    path = d / safe_name(filename)
    path.write_bytes(data)
    return str(path)


def read(path: str) -> bytes:
    return Path(path).read_bytes()


def remove_document(kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    shutil.rmtree(document_dir(kb_id, doc_id), ignore_errors=True)


def remove_kb(kb_id: uuid.UUID) -> None:
    shutil.rmtree(Path(get_settings().storage_dir) / str(kb_id), ignore_errors=True)
