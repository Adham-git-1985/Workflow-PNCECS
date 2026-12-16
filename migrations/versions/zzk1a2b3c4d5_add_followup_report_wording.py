"""add editable structured wording to employee follow-up items

Revision ID: zzk1a2b3c4d5
Revises: zzj0f1a2b3c4
Create Date: 2026-12-16 00:00:00

"""

from alembic import op
import sqlalchemy as sa


revision = "zzk1a2b3c4d5"
down_revision = "zzj0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "employee_followup_items",
        sa.Column("report_title", sa.Text(), nullable=True),
    )
    op.add_column(
        "employee_followup_items",
        sa.Column("report_detail", sa.Text(), nullable=True),
    )
    op.add_column(
        "employee_followup_items",
        sa.Column("ai_title", sa.Text(), nullable=True),
    )
    op.add_column(
        "employee_followup_items",
        sa.Column("ai_detail", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("employee_followup_items", "ai_detail")
    op.drop_column("employee_followup_items", "ai_title")
    op.drop_column("employee_followup_items", "report_detail")
    op.drop_column("employee_followup_items", "report_title")
