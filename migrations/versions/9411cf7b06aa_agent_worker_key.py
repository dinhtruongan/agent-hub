"""Add a revocable worker credential per agent."""

import sqlalchemy as sa
from alembic import op

revision = "9411cf7b06aa"
down_revision = "66f66ce99f34"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agents") as batch:
        batch.add_column(sa.Column("worker_key_hash", sa.String(64), nullable=True))
        batch.create_unique_constraint("uq_agents_worker_key_hash", ["worker_key_hash"])


def downgrade() -> None:
    with op.batch_alter_table("agents") as batch:
        batch.drop_constraint("uq_agents_worker_key_hash", type_="unique")
        batch.drop_column("worker_key_hash")
