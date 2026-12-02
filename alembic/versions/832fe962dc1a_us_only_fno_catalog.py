"""Retire non-U.S. F&O families from the app catalog."""

import sqlalchemy as sa
from alembic import op


revision = "832fe962dc1a"
down_revision = "a0ecb49d20aa"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("assets", sa.Column("is_listed", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute("UPDATE assets SET is_listed = false WHERE category = 'FNO_FAMILY' AND market <> 'US'")


def downgrade():
    op.drop_column("assets", "is_listed")
