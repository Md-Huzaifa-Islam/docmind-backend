from dataclasses import dataclass
from typing import Protocol

FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_DOC = "application/vnd.google-apps.document"
GOOGLE_SLIDES = "application/vnd.google-apps.presentation"

# Drive MIME type -> (how to fetch it, export MIME or None, file extension for the parser).
SUPPORTED: dict[str, tuple[str | None, str]] = {
    GOOGLE_DOC: ("text/markdown", ".md"),
    GOOGLE_SLIDES: ("text/plain", ".txt"),
    "application/pdf": (None, ".pdf"),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (None, ".docx"),
    "text/markdown": (None, ".md"),
    "text/x-markdown": (None, ".md"),
    "text/plain": (None, ".txt"),
}

KIND_LABELS = {
    "application/vnd.google-apps.spreadsheet": "Google Sheets",
    "application/vnd.google-apps.form": "Google Forms",
    "application/vnd.google-apps.shortcut": "shortcut",
}


@dataclass(frozen=True)
class DriveItem:
    id: str
    name: str
    mime: str
    # Drive's per-file version number: it changes on every content or metadata edit.
    version: str
    web_url: str
    size: int | None = None
    modified: str | None = None

    @property
    def is_folder(self) -> bool:
        return self.mime == FOLDER_MIME

    def unsupported_reason(self) -> str | None:
        if self.mime in SUPPORTED:
            return None
        if self.mime.startswith("application/vnd.google-apps."):
            label = KIND_LABELS.get(self.mime, self.mime.rsplit(".", 1)[-1].title())
            return f"{label} files aren't supported yet"
        if self.mime.startswith(("image/", "video/", "audio/")):
            return "Images, audio and video aren't indexed"
        return f"Unsupported file type ({self.mime})"

    def filename(self) -> str:
        """A file name whose extension tells the parser what it is."""
        ext = SUPPORTED[self.mime][1]
        return self.name if self.name.lower().endswith(ext) else f"{self.name}{ext}"


class DriveError(Exception):
    """A Drive call failed (network, quota, not found)."""


class DriveAuthError(DriveError):
    """The grant is no longer valid (revoked, expired, password change): the admin must reconnect."""


class DriveClient(Protocol):
    def account_email(self) -> str: ...

    def get(self, item_id: str) -> DriveItem: ...

    def children(self, folder_id: str) -> list[DriveItem]: ...

    def download(self, item: DriveItem) -> bytes: ...
