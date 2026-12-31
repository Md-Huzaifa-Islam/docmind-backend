"""A fixture "Northwind Shared Drive" that behaves like Drive: nested folders, Google Docs (exported as Markdown),
a PDF, a DOCX, plus files the connector must skip. Used by the demo and the tests (DRIVE_PROVIDER=mock).

Tests change it (edit, delete, move) through `MockDriveState` to check what a sync does.
"""

import io
from dataclasses import dataclass, field, replace

from docmind.drive.types import FOLDER_MIME, GOOGLE_DOC, DriveError, DriveItem

ACCOUNT = "drive-demo@northwind.example"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

ESCALATION = """# Escalation playbook

## Severity levels
- **P1**: the whole workspace is down or data is at risk. First response within 15 minutes, around the clock. Page the on-call engineer through PagerDuty.
- **P2**: a core feature (sync, sign-in, exports) is broken for many users. First response within 1 hour during business hours.
- **P3**: a feature is degraded or a workaround exists. First response within 1 business day.
- **P4**: questions and feature requests. First response within 2 business days.

## When to escalate
Escalate to the support lead when a customer on the Enterprise plan reports a P1 or P2, when a ticket has been reopened twice, or when a customer mentions cancelling.

## Hand-off notes
Every escalation needs the workspace ID, the time the problem started (with time zone), and the steps already tried.
"""

HOLIDAY = """# Holiday support hours 2027

Support is closed on January 1 and December 25, 2027.

On December 24 and December 31, 2027, live chat runs from 9:00 to 13:00 CET only. Email tickets are answered the next business day.

P1 incidents are covered by the on-call engineer every day of the year, including holidays.
"""

SALESFORCE = """# Salesforce sync: field mapping

Northwind syncs Accounts, Contacts and Opportunities from Salesforce every 15 minutes.

## Default mapping
- Salesforce Account Name maps to Northwind Company.
- Salesforce Opportunity Stage maps to Northwind Deal Stage. Custom stages need a mapping rule in Settings, Integrations, Salesforce.
- Salesforce Owner maps to the Northwind user with the same email address.

## Limits
The sync reads at most 50,000 records per object. Formula fields are read-only in Northwind.
"""

SALARY = """# Salary bands 2027 (confidential)

This document is for HR only and must not be shared with support or sales.
"""

ZAPIER_PARAS = [
    ("Zapier integration guide", "title"),
    ("Connect Northwind to Zapier", "h1"),
    (
        "Open Settings, Integrations, Zapier and click Generate API key. Paste the key into the Northwind app in Zapier.",
        "p",
    ),
    ("Triggers", "h1"),
    (
        "Northwind offers three triggers: New task, Task completed and New comment. Triggers fire within two minutes.",
        "p",
    ),
    ("Actions", "h1"),
    (
        "Zapier can create tasks and add comments. Each Zap counts toward the plan's automation limit: 1,000 runs per month on Team, unlimited on Enterprise.",
        "p",
    ),
]

RESIDENCY_LINES = [
    "Data residency FAQ",
    "Where is customer data stored?",
    "Northwind stores workspace data in the region chosen at sign-up: EU (Frankfurt) or US (Virginia).",
    "Backups stay in the same region and are kept for 35 days.",
    "Can a workspace move between regions?",
    "Yes. Enterprise customers can request a region move through support. The move takes up to 5 business days and the workspace is read-only for about 2 hours.",
]


def _pdf(lines: list[str]) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for i, line in enumerate(lines):
        pdf.set_font(
            "Helvetica", style="B" if i == 0 or line.endswith("?") else "", size=16 if i == 0 else 12
        )
        pdf.multi_cell(0, 8, line)
        pdf.ln(2)
    return bytes(pdf.output())


def _docx(paras: list[tuple[str, str]]) -> bytes:
    from docx import Document as Docx

    d = Docx()
    for text, kind in paras:
        if kind == "title":
            d.add_heading(text, level=0)
        elif kind == "h1":
            d.add_heading(text, level=1)
        else:
            d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@dataclass
class MockFile:
    item: DriveItem
    parent: str
    content: str | None = None  # text for Google Docs / text files; binary files are generated
    trashed: bool = False


def _file(id: str, name: str, mime: str, parent: str, content: str | None = None) -> MockFile:
    return MockFile(
        DriveItem(id=id, name=name, mime=mime, version="1", web_url=f"https://drive.google.com/open?id={id}"),
        parent,
        content,
    )


def _fixture() -> dict[str, MockFile]:
    files = [
        _file("f-support", "Support playbooks", FOLDER_MIME, "root"),
        _file("d-escalation", "Escalation playbook", GOOGLE_DOC, "f-support", ESCALATION),
        _file("d-holiday", "Holiday support hours 2027", GOOGLE_DOC, "f-support", HOLIDAY),
        _file("s-volume", "Ticket volume Q4", "application/vnd.google-apps.spreadsheet", "f-support"),
        _file("f-product", "Product docs", FOLDER_MIME, "root"),
        _file("p-residency", "Data residency FAQ.pdf", "application/pdf", "f-product"),
        _file("i-arch", "architecture.png", "image/png", "f-product"),
        _file("f-integrations", "Integrations", FOLDER_MIME, "f-product"),
        _file("w-zapier", "Zapier integration guide.docx", DOCX, "f-integrations"),
        _file("d-salesforce", "Salesforce sync: field mapping", GOOGLE_DOC, "f-integrations", SALESFORCE),
        _file("f-hr", "HR (confidential)", FOLDER_MIME, "root"),
        _file("d-salary", "Salary bands 2027", GOOGLE_DOC, "f-hr", SALARY),
    ]
    return {f.item.id: f for f in files}


@dataclass
class MockDriveState:
    files: dict[str, MockFile] = field(default_factory=_fixture)
    # Ids that make the next download fail (tests of per-file errors).
    failing: set[str] = field(default_factory=set)

    def reset(self) -> None:
        self.files = _fixture()
        self.failing = set()

    def _bump(self, f: MockFile) -> None:
        f.item = replace(f.item, version=str(int(f.item.version) + 1))

    def edit(self, item_id: str, content: str) -> None:
        f = self.files[item_id]
        f.content = content
        self._bump(f)

    def trash(self, item_id: str) -> None:
        self.files[item_id].trashed = True

    def move(self, item_id: str, new_parent: str) -> None:
        f = self.files[item_id]
        f.parent = new_parent
        self._bump(f)

    def add(self, item_id: str, name: str, mime: str, parent: str, content: str | None = None) -> None:
        self.files[item_id] = _file(item_id, name, mime, parent, content)


STATE = MockDriveState()


class MockDrive:
    def account_email(self) -> str:
        return ACCOUNT

    def get(self, item_id: str) -> DriveItem:
        if item_id == "root":
            return DriveItem(
                id="root",
                name="My Drive",
                mime=FOLDER_MIME,
                version="",
                web_url="https://drive.google.com/drive/my-drive",
            )
        f = STATE.files.get(item_id)
        if f is None or f.trashed:
            raise DriveError("Not found in Google Drive (deleted, or no longer shared with this account)")
        return f.item

    def children(self, folder_id: str) -> list[DriveItem]:
        kids = [f.item for f in STATE.files.values() if f.parent == folder_id and not f.trashed]
        return sorted(kids, key=lambda i: (not i.is_folder, i.name.lower()))

    def download(self, item: DriveItem) -> bytes:
        if item.id in STATE.failing:
            raise DriveError("Google Drive returned 500 (backendError)")
        f = STATE.files[item.id]
        if f.content is not None:
            return f.content.encode()
        if item.id == "p-residency":
            return _pdf(RESIDENCY_LINES)
        if item.id == "w-zapier":
            return _docx(ZAPIER_PARAS)
        raise DriveError("No content")
