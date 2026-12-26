"""Persist reviewed widget evidence and enforce one active crawl per widget."""

import sqlalchemy as sa
from alembic import op

revision = '8d62c7ae901f'
down_revision = '43bb17a6f2e9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('chat_widget_message', sa.Column('approved_evidence_ids', sa.JSON(), nullable=True))
    op.add_column('chat_widget_crawl_run', sa.Column('attempt_id', sa.Text(), nullable=True))
    # Older workers must be stopped before applying this migration.
    op.execute("UPDATE chat_widget_crawl_run SET status = 'cancelled' WHERE status IN ('pending', 'running')")
    op.execute("UPDATE chat_widget_crawl_run SET extend_status = 'cancelled' WHERE extend_status IN ('pending', 'running')")
    active = sa.text("status IN ('pending', 'running') OR extend_status IN ('pending', 'running')")
    op.create_index('uq_chat_widget_active_crawl', 'chat_widget_crawl_run', ['widget_id'], unique=True,
                    sqlite_where=active, postgresql_where=active)
    op.create_table(
        'chat_widget_evidence',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('widget_id', sa.Text(), sa.ForeignKey('chat_widget.id', ondelete='CASCADE'), nullable=False),
        sa.Column('collection_id', sa.Text(), nullable=False),
        sa.Column('item_key', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('content_hash', sa.Text(), nullable=False),
        sa.Column('policy_revision', sa.Text(), nullable=False),
        sa.Column('scanner_version', sa.Text(), nullable=False),
        sa.Column('file_id', sa.Text(), nullable=True),
        sa.Column('source_urls', sa.JSON(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_chat_widget_evidence_widget_id', 'chat_widget_evidence', ['widget_id'])
    op.create_index('ix_chat_widget_evidence_file_id', 'chat_widget_evidence', ['file_id'])


def downgrade():
    op.drop_table('chat_widget_evidence')
    op.drop_index('uq_chat_widget_active_crawl', table_name='chat_widget_crawl_run')
    with op.batch_alter_table('chat_widget_crawl_run') as batch:
        batch.drop_column('attempt_id')
    with op.batch_alter_table('chat_widget_message') as batch:
        batch.drop_column('approved_evidence_ids')
