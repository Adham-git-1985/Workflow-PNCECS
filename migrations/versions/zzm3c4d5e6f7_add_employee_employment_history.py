"""Store dated employee employment and assignment snapshots."""
from alembic import op
import sqlalchemy as sa


revision = "zzm3c4d5e6f7"
down_revision = "zzl2b3c4d5e6"
branch_labels = depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("employee_employment_history"):
        return

    op.create_table(
        "employee_employment_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("effective_from", sa.String(length=10), nullable=True),
        sa.Column("effective_to", sa.String(length=10), nullable=True),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    )
    op.create_index(
        "ix_employee_employment_history_user_id",
        "employee_employment_history",
        ["user_id"],
    )
    op.create_index(
        "ix_employee_employment_history_effective_from",
        "employee_employment_history",
        ["effective_from"],
    )
    op.create_index(
        "ix_employee_employment_history_effective_to",
        "employee_employment_history",
        ["effective_to"],
    )
    op.create_index(
        "ix_employee_employment_history_user_period",
        "employee_employment_history",
        ["user_id", "effective_from", "effective_to"],
    )


def downgrade():
    op.drop_table("employee_employment_history")
