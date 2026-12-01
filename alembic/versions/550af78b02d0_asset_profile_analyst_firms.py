"""Cache recent analyst firm names with the PostgreSQL asset profile."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY


revision = "550af78b02d0"
down_revision = "379b0df584ab"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("asset_profiles", sa.Column("analyst_firms", ARRAY(sa.Text())))


def downgrade():
    op.drop_column("asset_profiles", "analyst_firms")
