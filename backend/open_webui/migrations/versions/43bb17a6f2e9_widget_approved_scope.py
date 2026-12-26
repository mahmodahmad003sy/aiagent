"""Store approved scope labels for widget follow-up questions."""

from alembic import op
import sqlalchemy as sa

revision = '43bb17a6f2e9'
down_revision = '91f26a08bd45'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('chat_widget_message', sa.Column('approved_scope', sa.JSON(none_as_null=True), nullable=True))
    op.add_column('chat_widget_message', sa.Column('content_policy_revision', sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table('chat_widget_message') as batch:
        batch.drop_column('content_policy_revision')
        batch.drop_column('approved_scope')
