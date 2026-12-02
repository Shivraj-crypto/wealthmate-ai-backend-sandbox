"""Keep rolling futures' previous close alongside the reference quote."""

import sqlalchemy as sa
from alembic import op


revision = "ab21dd4d1f0c"
down_revision = "832fe962dc1a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fno_families", sa.Column("reference_previous_close", sa.Numeric(28, 10)))


def downgrade():
    op.drop_column("fno_families", "reference_previous_close")
