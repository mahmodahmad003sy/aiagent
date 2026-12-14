"""Add persistent widget budget accounting."""

import sqlalchemy as sa
from alembic import op

revision = '51b6fe0b0c23'
down_revision = '39d28baf640e'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'widget_budget_ledger',
        sa.Column('owner_key', sa.String(64), primary_key=True),
        sa.Column('touched', sa.BigInteger(), nullable=False),
        sa.Column('state', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('widget_budget_ledger')
