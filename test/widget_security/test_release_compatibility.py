"""Rehearse the additive upgrade and check the previous release's Alembic graph."""

import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from alembic.util import CommandError


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = 'backend/open_webui/migrations'
PREVIOUS_RELEASE = '0e27bef56'
PREVIOUS_HEAD = '43bb17a6f2e9'
CANDIDATE_HEAD = '3c51ba7908de'
sys.path.insert(0, str(ROOT / 'backend'))


class ReleaseCompatibilityTest(unittest.TestCase):
    def test_s10_04_previous_release_cannot_open_retained_alembic_head(self):
        if '--fixture' not in sys.argv:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = {key: value for key, value in os.environ.items() if key.upper() in {
                    'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC',
                }}
                env.update(
                    DATA_DIR=temporary, DATABASE_URL=f'sqlite:///{(root / "loader.sqlite").as_posix()}',
                    HOME=temporary, USERPROFILE=temporary, WEBUI_SECRET_KEY='synthetic-stage10-migration',
                    ENABLE_DB_MIGRATIONS='false', OFFLINE_MODE='true', PYTHONUTF8='1',
                )
                subprocess.run([sys.executable, __file__, '--fixture'], cwd=temporary, env=env,
                               check=True, timeout=90)
            return
        archive = subprocess.check_output(['git', 'archive', PREVIOUS_RELEASE, MIGRATIONS], cwd=ROOT, timeout=30)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(path, filter='data')
            previous = ScriptDirectory(str(path / MIGRATIONS))
            candidate = ScriptDirectory(str(ROOT / MIGRATIONS))
            self.assertEqual(previous.get_current_head(), PREVIOUS_HEAD)
            self.assertIn(CANDIDATE_HEAD, candidate.get_heads())
            engine = sa.create_engine(f'sqlite:///{(path / "release.sqlite").as_posix()}')
            try:
                with engine.begin() as conn:
                    conn.exec_driver_sql('CREATE TABLE chat_widget (id TEXT PRIMARY KEY, enabled BOOL)')
                    conn.exec_driver_sql('CREATE TABLE chat_widget_message (id TEXT PRIMARY KEY)')
                    conn.exec_driver_sql('CREATE TABLE chat_widget_crawl_run '
                                         '(widget_id TEXT, status TEXT, extend_status TEXT)')
                    conn.exec_driver_sql("INSERT INTO chat_widget VALUES ('fixture', 0)")
                    conn.exec_driver_sql("INSERT INTO chat_widget_crawl_run VALUES ('fixture', 'running', 'pending')")
                    migration = MigrationContext.configure(conn)
                    migration.stamp(previous, PREVIOUS_HEAD)
                    revisions = list(candidate.iterate_revisions(CANDIDATE_HEAD, PREVIOUS_HEAD))
                    with Operations.context(migration):
                        for revision in reversed(revisions):
                            revision.module.upgrade()
                    migration.stamp(candidate, CANDIDATE_HEAD)
                    heads = migration.get_current_heads()
                    self.assertEqual(heads, (CANDIDATE_HEAD,))
                    self.assertEqual(conn.exec_driver_sql(
                        'SELECT status, extend_status FROM chat_widget_crawl_run'
                    ).one(), ('cancelled', 'cancelled'))
                    self.assertEqual(conn.exec_driver_sql('SELECT enabled FROM chat_widget').scalar(), 0)
                    tables = sa.inspect(conn).get_table_names()
                    self.assertIn('chat_widget_evidence', tables)
                    self.assertIn('widget_policy_change', tables)
                    with self.assertRaisesRegex(CommandError, CANDIDATE_HEAD):
                        previous._upgrade_revs('head', heads)
                    self.assertEqual(migration.get_current_heads(), heads)
                    self.assertEqual(conn.exec_driver_sql('SELECT enabled FROM chat_widget').scalar(), 0)
            finally:
                engine.dispose()


if __name__ == '__main__':
    if '--fixture' in sys.argv:
        from unittest.mock import patch

        with patch('dotenv.find_dotenv', return_value=''), patch('dotenv.load_dotenv', return_value=False):
            ReleaseCompatibilityTest().test_s10_04_previous_release_cannot_open_retained_alembic_head()
    else:
        unittest.main()
