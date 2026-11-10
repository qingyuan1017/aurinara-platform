"""Add immutable agent metadata for product-service invocation.

Revision ID: 0015_agent_service_contract
Revises: 0014_workspaces
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_agent_service_contract"
down_revision: str | None = "0014_workspaces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

json_type = sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column(
        "playground_agents",
        sa.Column(
            "capabilities",
            json_type,
            nullable=False,
            server_default=sa.text("'[\"playground\"]'::jsonb"),
        ),
    )
    op.add_column(
        "playground_agents",
        sa.Column(
            "provider", sa.String(64), nullable=False, server_default="aws_bedrock"
        ),
    )
    op.add_column(
        "playground_agents",
        sa.Column("model_id", sa.String(512), nullable=False, server_default="unspecified"),
    )


def downgrade() -> None:
    op.drop_column("playground_agents", "model_id")
    op.drop_column("playground_agents", "provider")
    op.drop_column("playground_agents", "capabilities")
