"""Independent attendance report reviews."""
from alembic import op
import sqlalchemy as sa

revision = "zzl2b3c4d5e6"
down_revision = "zzk1a2b3c4d5"
branch_labels = depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("attendance_followup"):
        return
    op.create_table(
        "attendance_followup",
        sa.Column("key", sa.String(90), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("day", sa.String(10)),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.Column("reply", sa.Text()),
        sa.Column("note", sa.Text()),
        sa.Column("proposal", sa.String(32)),
        sa.Column("editor_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("updated_at", sa.DateTime()),
        sa.Column("version", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("attendance_followup")
