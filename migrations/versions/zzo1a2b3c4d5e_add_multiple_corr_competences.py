"""Store multiple competence targets for correspondence records."""
from alembic import op
import sqlalchemy as sa


revision = "zzo1a2b3c4d5e"
down_revision = "zzn4d5e6f7a8"
branch_labels = depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in ("corr_inbound", "corr_outbound"):
        if not inspector.has_table(table):
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "competence_targets_json" not in columns:
            op.add_column(
                table,
                sa.Column("competence_targets_json", sa.Text(), nullable=True),
            )
            inspector = sa.inspect(bind)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in ("corr_outbound", "corr_inbound"):
        if not inspector.has_table(table):
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "competence_targets_json" in columns:
            op.drop_column(table, "competence_targets_json")
            inspector = sa.inspect(bind)
