"""Remove unused agent provider and model metadata.

Revision ID: 0016_remove_agent_provider_model
Revises: 0015_agent_service_contract
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_remove_agent_provider_model"
down_revision: str | None = "0015_agent_service_contract"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("playground_agents", "model_id")
    op.drop_column("playground_agents", "provider")


def downgrade() -> None:
    op.add_column(
        "playground_agents",
        sa.Column("provider", sa.String(64), nullable=False, server_default="aws_bedrock"),
    )
    op.add_column(
        "playground_agents",
        sa.Column("model_id", sa.String(512), nullable=False, server_default="unspecified"),
    )
