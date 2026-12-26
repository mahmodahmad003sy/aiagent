"""Persist owner policy revisions without changing existing widget grants."""

import sqlalchemy as sa
from alembic import op

revision = '3c51ba7908de'
down_revision = '8d62c7ae901f'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'widget_policy_change',
        sa.Column('widget_id', sa.Text(), sa.ForeignKey('chat_widget.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('revision', sa.BigInteger(), primary_key=True),
        sa.Column('actor_id', sa.Text(), nullable=False),
        sa.Column('changed_at', sa.BigInteger(), nullable=False),
        sa.Column('previous_policy', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('policy', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('changed_fields', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('widget_policy_change')
