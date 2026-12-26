"""Store approved citation destinations with widget replies."""

from alembic import op
import sqlalchemy as sa

revision = '91f26a08bd45'
down_revision = '2b607df73c94'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('chat_widget_message', sa.Column('approved_source_urls', sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table('chat_widget_message') as batch:
        batch.drop_column('approved_source_urls')
