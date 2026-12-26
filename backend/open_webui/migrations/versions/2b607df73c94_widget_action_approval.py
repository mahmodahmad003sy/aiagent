"""Store single-use widget action approvals."""

import sqlalchemy as sa
from alembic import op

revision = '2b607df73c94'
down_revision = '51b6fe0b0c23'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'widget_action_approval',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('widget_id', sa.Text(), nullable=False),
        sa.Column('session_id', sa.Text(), nullable=False),
        sa.Column('actor_id', sa.Text(), nullable=False),
        sa.Column('revision', sa.BigInteger(), nullable=False),
        sa.Column('binding', sa.String(64), nullable=False),
        sa.Column('effect_key', sa.String(64), unique=True),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.Column('state', sa.String(12), nullable=False),
    )
    op.create_index('ix_widget_action_approval_expires_at', 'widget_action_approval', ['expires_at'])


def downgrade():
    op.drop_table('widget_action_approval')
