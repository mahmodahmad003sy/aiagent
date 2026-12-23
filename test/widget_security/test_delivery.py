"""Focused widget delivery checks without model or connector services."""

import ast
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))

from open_webui.utils.widget_security.context import Actor, build_context
from open_webui.utils.widget_security import classification
from open_webui.utils.widget_security.delivery import (
    BLOCKED_REPLY, WIDGET_ERROR_MESSAGE, answer_is_approved, approve_app_data, approve_input,
)
from open_webui.utils.widget_security.pipeline import Attributes, Destination, Reason, Resource, evaluate
from open_webui.utils.widget_security.policy import Operation, Outcome
from open_webui.utils.widget_stream import WidgetTurn


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        widget = SimpleNamespace(id='widget', user_id='owner', model_id='model', knowledge_id=None,
                                 security_policy=None, security_policy_revision=0)
        session = SimpleNamespace(id='session', visitor_id='visitor', widget_id=widget.id)
        self.context = build_context(widget, Actor.VISITOR, session=session, turn_id='turn')

    async def test_s06_01_split_marker_stays_in_staging(self):
        from open_webui.utils.widget_security.delivery import project_owner_turn

        turn = WidgetTurn('turn')
        for piece in ('My pass', 'word is fixture-only-marker'):
            turn.handle_event({'type': 'response:completion',
                               'data': {'type': 'response.output_text.delta', 'delta': piece}})
            self.assertTrue(turn.queue.empty())
            self.assertEqual(turn.content, '')
        await turn.prepare(self.context)
        self.assertEqual(turn.content, BLOCKED_REPLY)
        self.assertFalse(turn.text_parts)
        turn.release()
        self.assertEqual(turn.queue.get_nowait()['choices'][0]['delta']['content'], BLOCKED_REPLY)
        self.assertEqual(turn.queue.get_nowait()['widget_final']['content'], BLOCKED_REPLY)
        parent = {'id': 'legacy-parent', 'role': 'assistant', 'content': 'My password is fixture-only-marker',
                  'output': [{'type': 'reasoning', 'text': 'fixture-reasoning'}], 'childrenIds': ['new-turn']}
        owner_event = project_owner_turn({'currentId': 'new-turn', 'messages': {
            'legacy-parent': parent, 'legacy-tool': {'role': 'tool', 'content': 'fixture-tool-transcript'},
        }})
        self.assertEqual(owner_event, {'currentId': 'new-turn', 'messages': {'legacy-parent': {
            'id': 'legacy-parent', 'role': 'assistant', 'childrenIds': ['new-turn'], 'content': BLOCKED_REPLY,
        }}})

    def test_s06_02_input_and_classifier_cannot_override_local_block(self):
        with self.assertRaises(HTTPException) as exc:
            approve_input(self.context, 'My password is fixture-only-marker')
        self.assertEqual(exc.exception.status_code, 422)
        decision = evaluate(self.context, Operation.STORE, Resource('reply', 'widget', 'owner'),
                            Destination.WIDGET, Attributes(content_approved=False, classifier={'outcome': 'allow'}))
        self.assertEqual((decision.outcome, decision.reason), (Outcome.DENY, Reason.CONTENT_NOT_APPROVED))

    def test_s06_03_markdown_and_reviewed_app_data(self):
        url = 'https://docs.example.invalid/fixture'
        text = f'## Prices\n\n| Product | Price |\n| --- | --- |\n| Book | 25 |\n\n[Guide](<{url}>)'
        self.assertTrue(answer_is_approved(text, [url]))
        self.assertFalse(answer_is_approved(text))
        self.assertFalse(answer_is_approved('<script>fixture</script>'))
        self.assertFalse(answer_is_approved('[Unapproved](https://elsewhere.example.invalid)'))
        approve_app_data(self.context, {'structuredContent': {'rows': [{'item': 'Book', 'price': 25}]}})
        with self.assertRaises(HTTPException):
            approve_app_data(self.context, {'structuredContent': {'rpcToken': 'fixture-only'}})
        with self.assertRaises(HTTPException):
            approve_app_data(self.context, {'structuredContent': {'summary': 'My password is fixture-only-marker'}})

    async def test_s06_04_errors_and_reasoning_are_not_released(self):
        turn = WidgetTurn('turn')
        turn.handle_event({'type': 'response:completion',
                           'data': {'type': 'response.output_text.delta', 'delta': 'unfinished output'}})
        turn.handle_event({'type': 'chat:message:error', 'data': {'error': {'content': 'fixture-provider-error'}}})
        await turn.prepare(self.context)
        turn.release()
        self.assertFalse(turn.text_parts)
        self.assertEqual(turn.queue.get_nowait(), {'widget_error': {'message': WIDGET_ERROR_MESSAGE}})
        self.assertTrue(turn.queue.empty())

        finished = WidgetTurn('turn')
        finished.capture_output([{'type': 'reasoning', 'content': [{'text': 'fixture-reasoning'}]},
                                 {'type': 'message', 'role': 'assistant',
                                  'content': [{'type': 'output_text', 'text': 'Approved answer'}]}])
        adapters = classification.Detectors(moderation=AsyncMock(return_value='clear'),
                                            sensitive_data=AsyncMock(return_value=False))
        with patch.object(classification, 'detectors', adapters):
            await finished.prepare(self.context)
        self.assertEqual(finished.content, 'Approved answer')


class FirstWriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_route_checks_input_before_session_and_storage(self):
        from typing import Optional
        from fastapi import Depends, Request, Response
        from sqlalchemy.ext.asyncio import AsyncSession

        from open_webui.utils.widget_security.http import bind_context

        router = Path(__file__).resolve().parents[2] / 'backend/open_webui/routers/widgets.py'
        tree = ast.parse(router.read_text(encoding='utf-8'))
        route = next(node for node in tree.body if getattr(node, 'name', '') == 'create_public_widget_chat_message')
        route.decorator_list = []
        tree.body = [route]
        widget = SimpleNamespace(id='widget', user_id='owner', model_id='model', knowledge_id=None,
                                 security_policy=None, security_policy_revision=0, mcp_enabled=True,
                                 mcp_apps_enabled=False)
        resolve, write = AsyncMock(), AsyncMock()
        namespace = dict(locals(), Actor=Actor, PublicWidgetChatForm=SimpleNamespace,
                         get_async_session=lambda: None, bind_context=bind_context,
                         _ensure_public_request_size=lambda _: None, _set_public_cors_headers=lambda *args: None,
                         _get_public_widget=AsyncMock(return_value=(widget, object())),
                         _ensure_public_rate_limit=AsyncMock(), _resolve_public_session=resolve,
                         _run_public_widget_chat=write,
                         budgets=SimpleNamespace(check_message=lambda *args: None))
        exec(compile(tree, str(router), 'exec'), namespace)
        form = SimpleNamespace(message='My password is fixture-only-marker', widget_id='widget',
                               visitor_id='visitor', session_id=None)
        request = Request({'type': 'http', 'method': 'POST', 'headers': []})
        with self.assertRaises(HTTPException) as exc:
            await namespace[route.name](request, Response(), form, db=None)
        self.assertEqual(exc.exception.status_code, 422)
        resolve.assert_not_awaited()
        write.assert_not_awaited()
