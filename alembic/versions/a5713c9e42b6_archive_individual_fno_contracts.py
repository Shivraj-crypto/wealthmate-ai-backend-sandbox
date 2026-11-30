"""Archive generated individual F&O contracts and retain catalog families."""

from alembic import op


revision = "a5713c9e42b6"
down_revision = "ed253c8b170f"
branch_labels = None
depends_on = None

ARCHIVE = "fno_contract_archive"
CONSTRAINT = "ck_assets_no_generated_fno_contracts"
GENERATED = "upper(category) IN ('FUTURE', 'OPTION') AND public_id LIKE 'FNO:%'"
DEPENDENTS = ("fno_contracts", "asset_provider_symbols", "history_sync", "history")


def upgrade():
    # Block an older worker from recreating the generated rows during cleanup.
    op.execute(f"ALTER TABLE assets ADD CONSTRAINT {CONSTRAINT} CHECK (NOT ({GENERATED})) NOT VALID")
    op.execute(f"CREATE SCHEMA {ARCHIVE}")
    op.execute(f"CREATE TABLE {ARCHIVE}.assets AS SELECT * FROM assets WHERE {GENERATED}")

    for table in DEPENDENTS:
        op.execute(f"""
            CREATE TABLE {ARCHIVE}.{table} AS
            SELECT live.* FROM {table} AS live
            JOIN {ARCHIVE}.assets AS archived ON live.asset_id = archived.id
        """)

    for table in reversed(DEPENDENTS):
        op.execute(f"""
            DELETE FROM {table} AS live
            USING {ARCHIVE}.assets AS archived
            WHERE live.asset_id = archived.id
        """)
    op.execute(f"DELETE FROM assets AS live USING {ARCHIVE}.assets AS archived WHERE live.id = archived.id")
    op.execute(f"ALTER TABLE assets VALIDATE CONSTRAINT {CONSTRAINT}")


def downgrade():
    op.drop_constraint(CONSTRAINT, "assets", type_="check")
    for table in ("assets", *DEPENDENTS):
        op.execute(f"INSERT INTO {table} SELECT * FROM {ARCHIVE}.{table}")
        op.execute(f"DROP TABLE {ARCHIVE}.{table}")
    op.execute(f"DROP SCHEMA {ARCHIVE}")
