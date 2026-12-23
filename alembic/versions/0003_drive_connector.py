"""google drive connector

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A new enum value can't be used in the transaction that adds it, so add it on its own.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE source_type ADD VALUE IF NOT EXISTS 'DRIVE'")

    op.create_table(
        "drive_connections",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "kb_id",
            sa.UUID(),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("account_email", sa.String(320), nullable=False, server_default=""),
        sa.Column("refresh_token_enc", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="connected"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "drive_roots",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "connection_id",
            sa.UUID(),
            sa.ForeignKey("drive_connections.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("folder_id", sa.String(200), nullable=False),
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("report", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("connection_id", "folder_id", name="uq_drive_root_folder"),
    )
    op.add_column("documents", sa.Column("external_id", sa.String(200), nullable=True))
    op.add_column("documents", sa.Column("external_version", sa.String(100), nullable=True))
    op.add_column(
        "documents",
        sa.Column(
            "drive_root_id", sa.UUID(), sa.ForeignKey("drive_roots.id", ondelete="SET NULL"), nullable=True
        ),
    )
    op.create_index(
        "uq_documents_kb_external",
        "documents",
        ["kb_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM documents WHERE source_type = 'DRIVE'")
    op.drop_index("uq_documents_kb_external", table_name="documents")
    op.drop_column("documents", "drive_root_id")
    op.drop_column("documents", "external_version")
    op.drop_column("documents", "external_id")
    op.drop_table("drive_roots")
    op.drop_table("drive_connections")
    # Postgres can't drop an enum value; DRIVE stays in source_type, unused.
