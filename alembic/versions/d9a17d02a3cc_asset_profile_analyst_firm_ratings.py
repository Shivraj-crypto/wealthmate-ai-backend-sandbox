"""Store the latest rating for each analyst firm in the asset profile."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "d9a17d02a3cc"
down_revision = "550af78b02d0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("asset_profiles", sa.Column("analyst_firm_ratings", JSONB()))


def downgrade():
    op.drop_column("asset_profiles", "analyst_firm_ratings")
