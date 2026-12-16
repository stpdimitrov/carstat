"""queue, fan-out, job records

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16 20:18:06.550660
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_records",
        sa.Column("job_id", sa.UUID(), nullable=False),
        sa.Column("record_id", sa.BigInteger(), nullable=False),
        sa.Column("change", sa.String(length=10), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["record_id"], ["records.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id", "record_id"),
    )
    op.create_index(op.f("ix_job_records_record_id"), "job_records", ["record_id"], unique=False)
    op.add_column("jobs", sa.Column("parent_id", sa.UUID(), nullable=True))
    op.add_column("jobs", sa.Column("queue", sa.String(length=20), nullable=True))
    op.add_column("jobs", sa.Column("webhook_url", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("tries", sa.Integer(), server_default="0", nullable=False))
    op.add_column("jobs", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f("ix_jobs_parent_id"), "jobs", ["parent_id"], unique=False)
    op.create_foreign_key("fk_jobs_parent_id", "jobs", "jobs", ["parent_id"], ["id"], ondelete="CASCADE")


def downgrade() -> None:
    op.drop_constraint("fk_jobs_parent_id", "jobs", type_="foreignkey")
    op.drop_index(op.f("ix_jobs_parent_id"), table_name="jobs")
    op.drop_column("jobs", "started_at")
    op.drop_column("jobs", "tries")
    op.drop_column("jobs", "webhook_url")
    op.drop_column("jobs", "queue")
    op.drop_column("jobs", "parent_id")
    op.drop_index(op.f("ix_job_records_record_id"), table_name="job_records")
    op.drop_table("job_records")
