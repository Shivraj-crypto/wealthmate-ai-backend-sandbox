"""Correct Yahoo's Sui and Uniswap quote symbols."""

import sqlalchemy as sa
from alembic import op


revision = "c183afbc9238"
down_revision = "41b192bacd83"
branch_labels = None
depends_on = None

SYMBOLS = (
    ("SUI-USD", "SUI20947-USD"),
    ("UNI-USD", "UNI7083-USD"),
)


def _change_symbol(public_id, old_symbol, new_symbol):
    op.execute(sa.text(
        """
        UPDATE asset_provider_symbols
        SET provider_symbol = :new_symbol, updated_at = now()
        WHERE provider = 'YAHOO' AND provider_symbol = :old_symbol
          AND asset_id IN (
              SELECT id FROM assets WHERE public_id = :public_id AND category = 'CRYPTO'
          )
        """
    ).bindparams(public_id=public_id, old_symbol=old_symbol, new_symbol=new_symbol))


def upgrade():
    for public_id, symbol in SYMBOLS:
        _change_symbol(public_id, public_id, symbol)


def downgrade():
    for public_id, symbol in SYMBOLS:
        _change_symbol(public_id, symbol, public_id)
