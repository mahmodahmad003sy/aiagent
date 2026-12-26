"""Local parser and migration checks for Stage 08."""

import importlib
import io
import sys
import unittest
import zipfile
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pypdf import PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))

from open_webui.utils.widget_evidence_parser import TEXT_LIMIT, extract


class EvidenceParserTests(unittest.TestCase):
    def test_pdf_without_text_matches_no_text_outcome(self):
        body = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(body)
        self.assertEqual(extract(body.getvalue(), 'pdf'), '')
        with self.assertRaises(ValueError):
            extract(b'ordinary text with a PDF filename', 'pdf')

    def test_office_type_and_expansion_limits(self):
        body = io.BytesIO()
        with zipfile.ZipFile(body, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types><Override ContentType="application/vnd.openxmlformats-'
                             'officedocument.wordprocessingml.document.main+xml"/></Types>')
            archive.writestr('word/document.xml', '<document><p><t>Workshop brochure</t></p></document>')
        self.assertEqual(extract(body.getvalue(), 'docx'), 'Workshop brochure')
        with self.assertRaises(ValueError):
            extract(body.getvalue(), 'pptx')
        with self.assertRaises(ValueError):
            extract(b'x' * (TEXT_LIMIT + 10), 'txt')
        with self.assertRaises(ValueError):
            extract(b'\x00binary', 'txt')


class EvidenceMigrationTests(unittest.TestCase):
    def test_claim_index_and_rollback_preserve_history(self):
        migration = importlib.import_module('open_webui.migrations.versions.8d62c7ae901f_widget_evidence')
        with sa.create_engine('sqlite://').begin() as connection:
            connection.exec_driver_sql('CREATE TABLE chat_widget (id TEXT PRIMARY KEY)')
            connection.exec_driver_sql('CREATE TABLE chat_widget_message (id TEXT PRIMARY KEY, approved_source_urls JSON)')
            connection.exec_driver_sql('''CREATE TABLE chat_widget_crawl_run (
                id TEXT PRIMARY KEY, widget_id TEXT, status TEXT, extend_status TEXT
            )''')
            connection.exec_driver_sql("INSERT INTO chat_widget_crawl_run VALUES ('old','w','completed','running')")
            connection.exec_driver_sql("INSERT INTO chat_widget_message VALUES ('m','[]')")
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                self.assertEqual(connection.exec_driver_sql(
                    "SELECT extend_status FROM chat_widget_crawl_run WHERE id='old'"
                ).scalar_one(), 'cancelled')
                connection.exec_driver_sql("INSERT INTO chat_widget_crawl_run VALUES ('crawl','w','pending',NULL,'a')")
                with self.assertRaises(sa.exc.IntegrityError):
                    connection.exec_driver_sql("INSERT INTO chat_widget_crawl_run VALUES ('extend','w','completed','running','b')")
                migration.downgrade()
            self.assertEqual(connection.exec_driver_sql('SELECT * FROM chat_widget_message').one(), ('m', '[]'))
