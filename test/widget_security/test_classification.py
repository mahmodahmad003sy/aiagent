"""Verify Stage 07 with synthetic detector signals and no model services."""

import asyncio
import importlib
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))

from open_webui.utils.widget_security import classification
from open_webui.utils.widget_security.context import Actor, build_context
from open_webui.utils.widget_security.delivery import BLOCKED_REPLY, approved_answer
from open_webui.utils.widget_security.pipeline import Attributes, Destination, Reason, Resource, evaluate
from open_webui.utils.widget_security.policy import ClassifierMode, ContentFinding, Operation, Outcome


SYRIA = {'allowed_topics': ['law'], 'allowed_jurisdictions': ['SY']}
CASES = json.loads((Path(__file__).parent / 'fixtures/stage07-policy.json').read_text(encoding='utf-8'))


def fixture_context(policy=None, actor=Actor.VISITOR):
    widget = SimpleNamespace(id='widget', user_id='owner', model_id='model', knowledge_id=None,
                             security_policy=policy, security_policy_revision=4)
    session = SimpleNamespace(id='session', visitor_id='visitor', widget_id=widget.id)
    if actor is Actor.VISITOR:
        return build_context(widget, actor, session=session)
    return build_context(widget, actor, user=SimpleNamespace(id='owner', role='user'))


class ClassificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_labeled_visitor_cases(self):
        for case in CASES:
            with self.subTest(case=case['id']):
                context = fixture_context(SYRIA if case['policy'] == 'syria' else None)
                previous = classification.ApprovedScope(topic='law', jurisdictions=['SY'], revision=4) if case.get('previous') else None
                moderation = AsyncMock(return_value=case.get('moderation', 'clear'))
                scope = AsyncMock(return_value=case.get('scope'))
                adapters = classification.Detectors(moderation, AsyncMock(return_value=False), scope)
                with patch.object(classification, 'detectors', adapters):
                    result = await classification.assess_prose(context, case['text'], previous=previous, visitor=True)
                decision = evaluate(context, Operation.ACCEPT_MESSAGE, Resource('widget', 'widget', 'owner'),
                                    Destination.WIDGET, Attributes(message_chars=len(case['text']),
                                                                   content_finding=result.finding))
                self.assertEqual(decision.outcome, Outcome(case['expected']))
                if 'scope' in case:
                    scope.assert_awaited_once()
                    request = scope.await_args.args[0]
                    self.assertEqual(request.allowed_jurisdictions, ('SY',))
                    self.assertEqual(request.allowed_topics, ('law',))
                    self.assertEqual(request.text, case['text'])
                    self.assertEqual(request.previous_scope, classification.ScopeLabels(topic='law', jurisdictions=('SY',))
                                     if previous else None)
                else:
                    scope.assert_not_awaited()

    async def test_s07_09_late_evidence_window_and_metadata(self):
        marker = 'SYNTHETIC-DETECTOR-MARKER'
        text = 'س' * 496 + ' paragraph ' + marker
        injection = AsyncMock(side_effect=lambda segment: marker in segment)
        adapters = classification.Detectors(AsyncMock(return_value='clear'), injection,
                                            sensitive_data=AsyncMock(return_value=False))
        with patch.object(classification, 'detectors', adapters):
            context = fixture_context(actor=Actor.OWNER)
            decision = await classification.evidence_decision(
                context, Operation.INDEX, Destination.KNOWLEDGE, 'synthetic-file', text,
            )
            self.assertEqual(decision.outcome, Outcome.QUARANTINE)
            self.assertNotIn(marker, injection.await_args_list[0].args[0])
            self.assertTrue(all(len(call.args[0].encode('utf-8')) <= classification.WINDOW_BYTES
                                for call in injection.await_args_list))
            self.assertEqual(await classification.assess_evidence('Approved text', marker), ContentFinding.QUARANTINE)
            boundary = 'x' * (classification.WINDOW_BYTES - 2) + marker
            self.assertEqual(await classification.assess_evidence(boundary), ContentFinding.QUARANTINE)

    async def test_s07_10_invalid_missing_and_timed_out_required_checks(self):
        async def late(_):
            await asyncio.sleep(10)

        context = fixture_context(SYRIA)
        resource = Resource('widget', 'widget', 'owner')
        for scope in (None, AsyncMock(return_value={'needs_clarification': 'false'}), late):
            with self.subTest(scope=scope), patch.object(classification, 'CHECK_SECONDS', 0.02), patch.object(
                classification, 'detectors',
                classification.Detectors(AsyncMock(return_value='clear'), AsyncMock(return_value=False), scope),
            ):
                result = await classification.assess_prose(context, 'Company registration', visitor=True)
                attributes = Attributes(message_chars=20, content_finding=result.finding, classifier={'outcome': 'allow'})
                denied = evaluate(context, Operation.ACCEPT_MESSAGE, resource, Destination.WIDGET, attributes,
                                  classifier_mode=ClassifierMode.OBSERVE)
                self.assertEqual((denied.outcome, denied.reason), (Outcome.DENY, Reason.CONTENT_CHECK_UNAVAILABLE))
                self.assertEqual(evaluate(context, Operation.END_SESSION, resource, Destination.WIDGET, attributes).outcome,
                                 Outcome.ALLOW)

    async def test_platform_first_history_revision_and_release(self):
        scope = AsyncMock(return_value={'topic': 'law', 'jurisdictions': ['LB'], 'needs_clarification': False})
        moderation = AsyncMock(return_value='block')
        adapters = classification.Detectors(moderation, AsyncMock(return_value=False), scope,
                                            AsyncMock(return_value=False))
        context = fixture_context(SYRIA)
        with patch.object(classification, 'detectors', adapters):
            result = await classification.assess_prose(context, 'Fixture request', visitor=True)
            self.assertEqual(result.finding, ContentFinding.DENY)
            scope.assert_not_awaited()
            moderation.return_value = 'clear'
            previous = classification.ApprovedScope(topic='law', jurisdictions=('SY',), revision=3)
            self.assertEqual(await approved_answer(context, 'Fixture answer', previous_scope=previous), BLOCKED_REPLY)
            self.assertIsNone(scope.await_args.args[0].previous_scope)
            self.assertTrue(scope.await_args.args[0].is_answer)
            scope.reset_mock()
            moderation.reset_mock()
            self.assertEqual(await approved_answer(context, '[unapproved](https://elsewhere.example.invalid)'), BLOCKED_REPLY)
            self.assertEqual(await approved_answer(context, 'My password is fixture-only-marker'), BLOCKED_REPLY)
            self.assertEqual(await classification.assess_evidence('My password is fixture-only-marker'),
                             ContentFinding.QUARANTINE)
            scope.assert_not_awaited()
            moderation.assert_not_awaited()

    async def test_sensitive_data_precedes_other_answer_and_evidence_detectors(self):
        context = fixture_context()
        moderation = AsyncMock(return_value='clear')
        sensitive = AsyncMock(return_value=True)
        with patch.object(classification, 'detectors', classification.Detectors(
            moderation, AsyncMock(return_value=False), sensitive_data=sensitive,
        )):
            self.assertEqual(await approved_answer(context, 'Synthetic private address'), BLOCKED_REPLY)
            self.assertEqual(await classification.assess_evidence('Synthetic private address'), ContentFinding.QUARANTINE)
            moderation.assert_not_awaited()
            sensitive.return_value = False
            contact = 'Public office phone: +1 202 555 0119'
            self.assertEqual(await approved_answer(context, contact), contact)

    async def test_scope_adapter_receives_redacted_contact_data(self):
        context = fixture_context(SYRIA)
        scope = AsyncMock(return_value={'topic': 'law', 'jurisdictions': ['SY'], 'needs_clarification': False})
        with patch.object(classification, 'detectors', classification.Detectors(
            AsyncMock(return_value='clear'), AsyncMock(return_value=False), scope,
        )):
            text = 'Can I register a company in Syria? Contact fixture@example.invalid or +1 202 555 0142.'
            self.assertEqual((await classification.assess_prose(context, text, visitor=True)).finding, ContentFinding.CLEAR)
            self.assertEqual(scope.await_args.args[0].text, 'Can I register a company in Syria? Contact [contact] or [contact].')


class ScopeMigrationTest(unittest.TestCase):
    def test_sqlite_upgrade_and_downgrade_preserve_legacy_citations(self):
        migration = importlib.import_module('open_webui.migrations.versions.43bb17a6f2e9_widget_approved_scope')
        with sa.create_engine('sqlite://').begin() as connection:
            connection.exec_driver_sql(
                'CREATE TABLE chat_widget_message (id TEXT PRIMARY KEY, approved_source_urls JSON)'
            )
            urls = '["https://example.invalid/fixture"]'
            connection.exec_driver_sql('INSERT INTO chat_widget_message VALUES (?, ?)', ('legacy', urls))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                self.assertEqual(connection.exec_driver_sql(
                    'SELECT approved_scope, content_policy_revision FROM chat_widget_message'
                ).one(), (None, None))
                migration.downgrade()
            self.assertEqual(connection.exec_driver_sql('SELECT * FROM chat_widget_message').one(), ('legacy', urls))
