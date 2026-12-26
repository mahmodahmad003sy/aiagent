"""Stage 09 policy checks and SQLite migration rehearsal on a disposable snapshot."""

import importlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
sys.path.insert(0, str(ROOT / 'scripts'))

from test_classification import fixture_context
from open_webui.utils.widget_security.classification import visitor_notice
from open_webui.utils.widget_security.pipeline import Attributes, Destination, Resource, evaluate
from open_webui.utils.widget_security.policy import ContentFinding, Operation, Outcome, PolicyOverride
from widget_policy_inventory import inventory, readonly, snapshot


class OwnerPolicyTest(unittest.TestCase):
    def test_owner_lists_only_restrict_the_shared_evaluator(self):
        context = fixture_context({'allowed_actions': ['a' * 64], 'allowed_knowledge_items': []})
        resource = Resource('reviewed', context.widget_id, context.owner_id)
        self.assertEqual(evaluate(context, Operation.READ_RESOURCE, resource, Destination.KNOWLEDGE,
                                  Attributes(knowledge_item_key='b' * 64)).outcome, Outcome.DENY)
        self.assertEqual(evaluate(context, Operation.EXECUTE, resource, Destination.TOOL,
                                  Attributes(action_key='b' * 64, action_approved=True)).outcome, Outcome.DENY)
        self.assertEqual(evaluate(context, Operation.EXECUTE, resource, Destination.TOOL,
                                  Attributes(action_key='a' * 64, action_approved=False)).outcome, Outcome.DENY)
        self.assertEqual(evaluate(context, Operation.EXECUTE, resource, Destination.TOOL,
                                  Attributes(action_key='a' * 64, action_approved=True)).outcome, Outcome.ALLOW)

    def test_scope_notice_cannot_override_platform_refusal_or_detector_outage(self):
        notices = PolicyOverride(scope_notices={'refusal_en': 'Review the permitted scope.'}).scope_notices
        self.assertEqual(visitor_notice(ContentFinding.DENY, 'Question', scoped=True, notices=notices),
                         'Review the permitted scope.')
        self.assertNotEqual(visitor_notice(ContentFinding.DENY, 'Question', notices=notices),
                            'Review the permitted scope.')
        self.assertNotEqual(visitor_notice(ContentFinding.UNAVAILABLE, 'Question', scoped=True, notices=notices),
                            'Review the permitted scope.')

    def test_s09_03_dry_inventory_and_schema_rollback(self):
        migration = importlib.import_module('open_webui.migrations.versions.3c51ba7908de_widget_policy_history')
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary) / 'legacy.sqlite'
            copy = Path(temporary) / 'disposable.sqlite'
            with closing(sqlite3.connect(fixture)) as connection, connection:
                connection.executescript('''
                    CREATE TABLE chat_widget (id TEXT PRIMARY KEY, enabled BOOL, mcp_enabled BOOL,
                        mcp_apps_enabled BOOL, knowledge_id TEXT, security_policy JSON, theme TEXT, token TEXT);
                    CREATE TABLE knowledge_file (knowledge_id TEXT, file_id TEXT);
                    CREATE TABLE chat_widget_evidence (widget_id TEXT, collection_id TEXT, file_id TEXT, status TEXT);
                    CREATE TABLE chat_widget_message (widget_id TEXT);
                    INSERT INTO chat_widget VALUES ('legacy', 0, 0, 0, 'kb', NULL, 'legacy-theme', 'fixture-embed');
                    INSERT INTO knowledge_file VALUES ('kb', 'approved'), ('kb', 'unknown');
                    INSERT INTO chat_widget_evidence VALUES ('legacy', 'kb', 'approved', 'published');
                    INSERT INTO chat_widget_message VALUES ('legacy');
                ''')
            original = fixture.read_bytes()
            with closing(readonly(fixture)) as connection:
                expected = inventory(connection)
                self.assertEqual(expected['unreviewed_files'], 1)
                self.assertFalse(expected['widgets'][0]['enabled'])
                self.assertTrue(expected['widgets'][0]['inherits_policy'])
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute('DELETE FROM chat_widget')
                snapshot(connection, copy)
            engine = sa.create_engine(f'sqlite:///{copy.as_posix()}')
            try:
                with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
                    self.assertIn('widget_policy_change', sa.inspect(connection).get_table_names())
                    self.assertEqual(connection.exec_driver_sql(
                        'SELECT enabled, mcp_enabled, mcp_apps_enabled, theme, token FROM chat_widget'
                    ).one(), (0, 0, 0, 'legacy-theme', 'fixture-embed'))
                    connection.exec_driver_sql(
                        'UPDATE chat_widget SET security_policy = ? WHERE id = ?', ('{"max_message_chars":80}', 'legacy')
                    )
                    connection.exec_driver_sql("UPDATE chat_widget_evidence SET status = 'revoked'")
                    migration.downgrade()
                    self.assertNotIn('widget_policy_change', sa.inspect(connection).get_table_names())
            finally:
                engine.dispose()
            with closing(readonly(copy)) as connection:
                self.assertEqual(inventory(connection)['unreviewed_files'], 2)
            with closing(readonly(fixture)) as connection:
                recovery = Path(temporary) / 'rollback.sqlite'
                snapshot(connection, recovery)
            with closing(readonly(recovery)) as connection:
                self.assertEqual(inventory(connection), expected)
                self.assertEqual(connection.execute(
                    'SELECT security_policy, theme, token FROM chat_widget'
                ).fetchone(), (None, 'legacy-theme', 'fixture-embed'))
            self.assertEqual(fixture.read_bytes(), original)
