"""Initial schema.

Revision ID: 0001
"""

from alembic import op

from cloud_guard.db import SCHEMA

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind().connection
    connection.executescript(SCHEMA)


def downgrade() -> None:
    connection = op.get_bind().connection
    connection.executescript(
        """
        DROP TABLE IF EXISTS settings;
        DROP TABLE IF EXISTS events;
        DROP TABLE IF EXISTS pending_growth;
        DROP TABLE IF EXISTS reservations;
        DROP TABLE IF EXISTS decisions;
        DROP TABLE IF EXISTS observations;
        DROP TABLE IF EXISTS resource_states;
        """
    )
