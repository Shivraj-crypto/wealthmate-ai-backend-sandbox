"""Store Yahoo's latest analyst rating distribution with each asset profile."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "a0ecb49d20aa"
down_revision = "d9a17d02a3cc"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("asset_profiles", sa.Column("analyst_rating_breakdown", JSONB()))


def downgrade():
    op.drop_column("asset_profiles", "analyst_rating_breakdown")
