"""Stage 02 acceptance cases with synthetic widget records and effects."""

import asyncio
import json
import logging
from contextlib import nullcontext
from contextvars import ContextVar
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request, status
from pydantic import ValidationError, field_validator

from test_apps_baseline import definitions, private_module
from open_webui.utils.widget_security import budgets
from open_webui.utils.widget_security.actions import ReviewedServer
from open_webui.utils.widget_security.audit import WidgetAccessLogFilter, WidgetLogFilter, log
from open_webui.utils.widget_security.context import Actor, build_context, widget_trace
from open_webui.utils.widget_security.http import WidgetRoute, authorize, authorize_completion, authorize_tool, bind_context
from open_webui.utils.widget_security.pipeline import Attributes, Destination, Reason, Resource, evaluate
from open_webui.utils.widget_security.policy import ClassifierMode, Operation, Outcome, PLATFORM_MESSAGE_LIMIT, PolicyOverride


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = SimpleNamespace(id='fixture-owner', role='user', model_dump=lambda: {'id': 'fixture-owner'})
        self.widget = SimpleNamespace(id='fixture-widget', user_id=self.owner.id, model_id='fixture-model',
                                      knowledge_id=None, security_policy=None, security_policy_revision=4,
                                      mcp_enabled=False, mcp_apps_enabled=True, mcp_app_tool_ids=['fixture-tool'])
        self.session = SimpleNamespace(id='synthetic-private-session', widget_id=self.widget.id, visitor_id='fixture-visitor',
                                       chat_id='fixture-chat', ended_at=None, hidden_at=None)
        self.model = AsyncMock()
        self.tool = AsyncMock(return_value={'result': 'fixture-read'})
        self.hide = AsyncMock()
        self.bridges = private_module('widget_bridges')
        self.bridges._apps['fixture-app'] = dict(session_id=self.session.id, tool_id='fixture-tool', expires=float('inf'),
                                                 requests=set(), turn_id='fixture-turn')
        attempts = patch('open_webui.utils.widget_security.budgets.ledger.attempt', new_callable=AsyncMock)
        attempts.start()
        self.addCleanup(attempts.stop)
        self.request_number = 0
        signer = patch('open_webui.utils.widget_security.identity._key', return_value=b'fixture-stage-three-key-material')
        signer.start()
        self.addCleanup(signer.stop)
        self.router = APIRouter(route_class=WidgetRoute)
        self.routes = definitions('routers/widgets.py', {
            'WidgetAppCall', 'widget_bridge_call', 'PublicWidgetChatForm', 'PublicWidgetChatResponse',
            'PublicWidgetSessionEndForm', 'create_public_widget_chat_message', 'end_public_widget_session',
            '_await_app_request',
        }, router=self.router, get_async_session=lambda: None, status=status, field_validator=field_validator,
            Users=SimpleNamespace(get_user_by_id=AsyncMock(return_value=self.owner)),
            Attributes=Attributes, budgets=budgets,
            PUBLIC_WIDGET_CHAT_MESSAGE_LIMIT=PLATFORM_MESSAGE_LIMIT, PUBLIC_WIDGET_REQUEST_BODY_LIMIT=65536,
            _ensure_public_request_size=lambda *args: None, _get_public_widget=self.resolve_widget,
            _get_public_widget_for_session_end=self.resolve_widget, _set_public_cors_headers=lambda *args: None,
            _ensure_public_rate_limit=AsyncMock(), _ensure_model_access=self.model,
            _ensure_app_bridge_access=AsyncMock(), _resolve_public_session=AsyncMock(return_value=(self.session, None)),
            current_widget_session=AsyncMock(return_value=self.widget), hide_widget_session=self.hide,
            valid_session_capability=lambda *args: True, request_origin=lambda *args: 'http://fixture',
            ChatWidgetSessions=SimpleNamespace(get_session_by_id_and_widget_id=AsyncMock(return_value=self.session)))
        app = FastAPI()
        app.include_router(self.router, prefix='/api/v1/widgets')
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture')
        self.addAsyncCleanup(self.client.aclose)
        destination = 'https://bridge.example.invalid/mcp'
        review = ReviewedServer(destination=destination, actions={
            'fixture_read': {'effect': 'read', 'visibility': ['app'], 'label': 'Read fixture',
                             'arguments_schema': {'type': 'object', 'properties': {}}}})
        module = SimpleNamespace(Valves=lambda **kwargs: None, _handle_app_request=self.tool,
                                 WIDGET_SESSION_ISOLATED=True, WIDGET_REVIEWED_DESTINATION=destination)
        for key, value in (('reviewed_bridge', (review, {})), ('load_reviewed_bridge', module)):
            mocked = patch(f'open_webui.utils.widget_security.actions.{key}', AsyncMock(return_value=value))
            mocked.start()
            self.addCleanup(mocked.stop)
        self.modules = {
            'open_webui.utils.mcp.widget_bridges': self.bridges,
            'open_webui.utils.plugin': SimpleNamespace(get_tool_module_from_cache=AsyncMock(return_value=(module, None))),
            'open_webui.models.tools': SimpleNamespace(Tools=SimpleNamespace(get_tool_valves_by_id=AsyncMock(return_value={}))),
        }

    async def resolve_widget(self, request, db, token=None, widget_id=None, **kwargs):
        if widget_id and widget_id != self.widget.id:
            raise HTTPException(401, 'Invalid widget')
        return self.widget, self.owner

    async def call_bridge(self):
        self.request_number += 1
        with patch.dict('sys.modules', self.modules):
            return await self.client.post('/api/v1/widgets/public/bridge/call', json={
                'widget_id': self.widget.id, 'session_id': self.session.id, 'visitor_id': self.session.visitor_id,
                'app_id': 'fixture-app', 'name': 'tools/call', 'arguments': {'name': 'fixture_read'},
                'request_id': str(self.request_number),
            })

    async def test_s02_01_model_and_app_share_policy(self):
        request = Request({'type': 'http', 'path': '/api/v1/widgets/public/chat'})
        request.state.widget_session_id = self.session.id
        model_tool = AsyncMock(return_value='fixture-read')
        # The existing tool resolver supplies the selected tool descriptor to the dispatch function.
        tool = {'tool_id': 'fixture-tool', 'callable': model_tool, 'type': 'local', 'widget_dispatch_authorized': True}
        execute = definitions('utils/middleware.py', {'execute_tool_call'},
                              resolve_tool_call=lambda call, tools: None, JSONCodec=json,
                              authorize_tool=authorize_tool, completion_context=lambda request: request.state.widget_security_context,
                              is_saved_chat_id=lambda chat_id: True,
                              get_updated_tool_function=AsyncMock(return_value=model_tool))['execute_tool_call']
        for allowed in (['execute', 'connect'], []):
            self.widget.security_policy = {'allowed_operations': allowed}
            bind_context(request, self.widget, Actor.VISITOR, session=self.session, turn_id='fixture-turn')
            with self.assertLogs(log, level='INFO') as captured:
                await execute({}, {'tools': {'fixture_read': tool}}, None, {
                    'function': {'name': 'fixture_read', 'arguments': '{}'},
                }, request=request)
                response = await self.call_bridge()
            rows = [json.loads(row.getMessage()) for row in captured.records]
            decisions = [row for row in rows if row['reason'] != 'request_rejected']
            execute_decisions = [row for row in decisions if row['operation'] == 'execute']
            self.assertGreaterEqual(len(execute_decisions), 2)
            self.assertEqual({(row['decision'], row['policy_revision']) for row in execute_decisions},
                             {('allow' if allowed else 'deny', '3.4')})
            self.assertEqual(response.status_code, 200 if allowed else 403)
        model_tool.assert_awaited_once()
        self.tool.assert_awaited_once()

    async def test_s02_02_client_claims_are_rejected_before_provider_or_tool(self):
        url = '/api/v1/widgets/public/chat'
        for key in ('owner_id', 'model_id', 'security_policy', 'security_policy_revision', 'permissions'):
            response = await self.client.post(url, json={'message': 'fixture question', key: 'client-claim'})
            self.assertEqual(response.status_code, 422)
            self.assertNotIn('client-claim', response.text)
        self.assertEqual((await self.client.post(url, json={'message': 'question', 'widget_id': 'other-widget'})).status_code, 401)
        self.widget.security_policy = {'max_message_chars': 3}
        self.assertEqual((await self.client.post(url, json={'message': 'question', 'request_id': 'fixture-request'})).status_code, 413)
        self.model.assert_not_awaited()
        self.tool.assert_not_awaited()

        request = Request({'type': 'http', 'path': url})
        with self.assertRaises(HTTPException):
            authorize_completion(request, self.owner, self.widget.model_id, initial=True)
        request.state.widget_session_id = self.session.id
        bind_context(request, self.widget, Actor.VISITOR, session=self.session)
        with self.assertRaises(HTTPException):
            authorize_completion(request, self.owner, 'other-model', initial=True)
        with self.assertRaises(HTTPException):
            authorize_completion(request, SimpleNamespace(id='other-owner'), self.widget.model_id, initial=True)
        regular = Request({'type': 'http', 'path': '/api/chat/completions'})
        authorize_completion(regular, self.owner, 'regular-model', initial=True)

    async def test_s02_03_unknown_operation_fails_closed(self):
        context = build_context(self.widget, Actor.VISITOR, session=self.session)
        with self.assertLogs(log, level='INFO') as captured, self.assertRaises(HTTPException):
            authorize(context, 'unregistered-operation', 'fixture-tool', Destination.TOOL)
        row = json.loads(captured.records[0].getMessage())
        self.assertEqual((row['operation'], row['decision'], row['reason']), ('unknown', 'deny', 'unknown_operation'))
        self.tool.assert_not_awaited()

    async def test_s02_04_audit_success_denial_timeout_and_beacon(self):
        marker_prompt = 'synthetic-private-prompt'
        marker_token = 'synthetic-private-token'
        marker_error = 'synthetic-private-exception'
        with self.assertLogs(log, level='INFO') as captured:
            self.assertEqual((await self.call_bridge()).status_code, 200)
            response = await self.client.post('/api/v1/widgets/public/chat', json={'message': marker_prompt, 'wrong': 1})
            self.assertEqual(response.status_code, 422)
            self.tool.side_effect = TimeoutError(marker_error)
            self.assertEqual((await self.call_bridge()).status_code, 502)
            path = '/api/v1/widgets/public/session/end'
            response = await self.client.post(path, params={'token': marker_token}, json={
                'widget_id': self.widget.id, 'session_id': self.session.id, 'visitor_id': self.session.visitor_id,
                'reason': 'page_hide',
            })
            self.assertEqual(response.status_code, 204, response.text)
        self.hide.assert_awaited_once()

        message = '%s - "%s %s HTTP/%s" %d'
        args = ('fixture', 'POST', f'{path}?token={marker_token}', '1.1', 204)
        access = logging.LogRecord('uvicorn.access', logging.INFO, __file__, 0, message, args, None)
        self.assertTrue(WidgetAccessLogFilter().filter(access))
        self.assertEqual(access.args[2], path)
        diagnostic = logging.LogRecord('fixture.provider', logging.ERROR, __file__, 0, '%s', (marker_error,), None)
        token = widget_trace.set('fixture-trace')
        try:
            self.assertTrue(WidgetLogFilter().filter(diagnostic))
        finally:
            widget_trace.reset(token)
        self.assertIn('fixture-trace', diagnostic.getMessage())
        rows = [json.loads(row.getMessage()) for row in captured.records]
        self.assertTrue(all(row['trace_id'] and row['latency_ms'] >= 0 for row in rows))
        self.assertIn(('execute', 'timeout', 'deny'), [(r['operation'], r['reason'], r['decision']) for r in rows])
        self.assertIn(('end_session', 'allowed', 'allow'), [(r['operation'], r['reason'], r['decision']) for r in rows])
        for marker in (self.session.id, marker_token, marker_prompt, marker_error, self.widget.id, self.owner.id):
            self.assertNotIn(marker, json.dumps(rows) + access.getMessage() + diagnostic.getMessage())

    def test_classifier_observation_cannot_override_mandatory_rules(self):
        context = build_context(self.widget, Actor.VISITOR, session=self.session)
        resource = Resource('fixture-tool', self.widget.id, self.owner.id)
        signal = Attributes(classifier={'outcome': 'quarantine'})
        enforced = evaluate(context, Operation.EXECUTE, resource, Destination.TOOL, signal,
                            classifier_mode=ClassifierMode.ENFORCE)
        observed = evaluate(context, Operation.EXECUTE, resource, Destination.TOOL, signal,
                            classifier_mode=ClassifierMode.OBSERVE)
        self.assertEqual((enforced.outcome, observed.outcome, observed.observed_classifier),
                         (Outcome.QUARANTINE, Outcome.ALLOW, Outcome.QUARANTINE))
        invalid = evaluate(context, Operation.EXECUTE, resource, Destination.TOOL, Attributes(classifier={'outcome': 'bogus'}))
        self.assertEqual(invalid.reason, Reason.CLASSIFIER_INVALID)
        self.widget.security_policy = {'allowed_operations': []}
        context = build_context(self.widget, Actor.VISITOR, session=self.session)
        denied = evaluate(context, Operation.EXECUTE, resource, Destination.TOOL, signal,
                          classifier_mode=ClassifierMode.OBSERVE)
        self.assertEqual(denied.reason, Reason.POLICY_RESTRICTED)
        self.assertEqual(evaluate(context, Operation.END_SESSION, resource, Destination.WIDGET, signal).outcome, Outcome.ALLOW)
        for override in ({'max_message_chars': PLATFORM_MESSAGE_LIMIT + 1}, {'classifier_mode': 'observe'},
                         {'allowed_operations': ['unknown']}):
            with self.assertRaises(ValidationError):
                PolicyOverride.model_validate(override)

    def test_owner_and_job_context_are_scoped(self):
        job = SimpleNamespace(id='fixture-job', widget_id=self.widget.id)
        other_user = SimpleNamespace(id='other-owner', role='user')
        self.assertIsNone(build_context(self.widget, Actor.JOB, user=other_user, job=job))
        self.assertIsNone(build_context(self.widget, Actor.JOB, user=self.owner, job=None))
        context = build_context(self.widget, Actor.JOB, user=self.owner, job=job)
        resource = Resource(job.id, self.widget.id, self.owner.id)
        self.assertEqual(evaluate(context, Operation.INDEX, resource, Destination.KNOWLEDGE).outcome, Outcome.ALLOW)
        self.assertEqual(evaluate(context, Operation.EXECUTE, resource, Destination.TOOL).reason, Reason.OUT_OF_SCOPE)

    async def test_job_loads_current_policy_before_running(self):
        job = SimpleNamespace(id='fixture-job', widget_id=self.widget.id, attempt_id='fixture-attempt')
        runner, finish = AsyncMock(), AsyncMock()
        run = definitions('routers/widget_crawl.py', {'_run_authorized_job', '_authorize_website'},
                          authorize=authorize, build_context=build_context, Actor=Actor, Operation=Operation,
                          crawl_attempt=ContextVar('fixture_attempt', default=job.attempt_id),
                          Destination=Destination, Users=SimpleNamespace(get_user_by_id=AsyncMock(return_value=self.owner)),
                          ChatWidgets=SimpleNamespace(get_widget_by_id=AsyncMock(return_value=self.widget)),
                          ChatWidgetCrawlRuns=SimpleNamespace(get_run_by_id_and_widget_id=AsyncMock(return_value=job),
                                                            finish_run=finish))['_run_authorized_job']
        cancel_event = asyncio.Event()
        with patch('open_webui.utils.widget_security.budgets.job_budget', return_value=nullcontext()):
            await run(self.widget.id, job.id, self.owner.id, 'fixture-trace', runner, cancel_event)
        self.widget.security_policy = {'allowed_operations': []}
        await run(self.widget.id, job.id, self.owner.id, 'fixture-trace', runner, cancel_event)
        runner.assert_awaited_once_with(cancel_event)
        finish.assert_awaited_once_with(job.id, 'failed', {}, error='Widget policy denied the operation')
