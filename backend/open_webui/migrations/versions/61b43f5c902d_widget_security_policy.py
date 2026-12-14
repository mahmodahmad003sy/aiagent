"""Add versioned widget policy overrides."""

from alembic import op
import sqlalchemy as sa

revision = '61b43f5c902d'
down_revision = 'a7d9e2f4b601'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('chat_widget') as batch:
        batch.add_column(sa.Column('security_policy', sa.JSON(), nullable=True))
        batch.add_column(sa.Column('security_policy_revision', sa.BigInteger(), nullable=False, server_default='0'))


def downgrade():
    with op.batch_alter_table('chat_widget') as batch:
        batch.drop_column('security_policy_revision')
        batch.drop_column('security_policy')
