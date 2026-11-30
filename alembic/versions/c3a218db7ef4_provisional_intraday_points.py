"""Distinguish live quote points from completed intraday candles."""

import sqlalchemy as sa
from alembic import op


revision = "c3a218db7ef4"
down_revision = "a5713c9e42b6"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("history", sa.Column("provisional", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("history", "provisional")
