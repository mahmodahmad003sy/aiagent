"""Track widget session revocation epochs."""

from alembic import op
import sqlalchemy as sa

revision = '39d28baf640e'
down_revision = '61b43f5c902d'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('chat_widget', 'chat_widget_session'):
        op.add_column(table, sa.Column('session_epoch', sa.BigInteger(), nullable=False, server_default='0'))


def downgrade():
    for table in ('chat_widget_session', 'chat_widget'):
        with op.batch_alter_table(table) as batch:
            batch.drop_column('session_epoch')
