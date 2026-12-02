"""Store the activity fields from the rolling futures quote."""

import sqlalchemy as sa
from alembic import op


revision = "f149c52a87d0"
down_revision = "ab21dd4d1f0c"
branch_labels = None
depends_on = None
FIELDS = {
    "reference_open": 10,
    "reference_day_high": 10,
    "reference_day_low": 10,
    "reference_volume": 8,
    "reference_week_52_high": 10,
    "reference_week_52_low": 10,
}


def upgrade():
    for name, scale in FIELDS.items():
        op.add_column("fno_families", sa.Column(name, sa.Numeric(28, scale)))


def downgrade():
    for name in FIELDS:
        op.drop_column("fno_families", name)
