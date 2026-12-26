"""Synthetic MCP effects at the app router, private queue, and logout boundary."""
import ast
import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import sys
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import HTMLResponse, Response

BACKEND = Path(__file__).resolve().parents[2] / 'backend/open_webui'
sys.path.insert(0, str(BACKEND.parent))

from open_webui.utils.widget_security.budgets import BudgetExceeded
from open_webui.utils.widget_security.actions import ReviewedServer
from open_webui.utils.widget_security.context import Actor, build_context
from open_webui.utils.widget_security.credentials import contains_likely_secret, is_credential_tool, requests_chat_credentials
from open_webui.utils.widget_security.http import WidgetRoute, authorize, bind_context, record_effect
from open_webui.utils.widget_security.identity import PRIVATE_SIGN_IN_REQUIRED, scoped_visitor_id, widget_connector_headers
from open_webui.utils.widget_security.pipeline import Destination, Reason
from open_webui.utils.widget_security.policy import Operation

APP_URI = 'ui://fixture/sign-in'
EMPTY_INPUT = {'type': 'object', 'properties': {}}
LOGIN_INPUT = {'type': 'object', 'properties': {'code': {'type': 'string'}}, 'required': ['code']}


def definitions(file, names, **dependencies):
    # Importing the complete router initializes application storage. Use the
    # checked-out definitions, including decorators, as in test_widget_feedback.
    path = BACKEND / file
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    tree.body = [node for node in tree.body if getattr(node, 'name', '') in names]
    namespace = dict(globals(), **dependencies)
    exec(compile(tree, str(path), 'exec'), namespace)
    return namespace


def private_module(name):
    spec = importlib.util.spec_from_file_location(name, BACKEND / f'utils/mcp/{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FixtureToolServer:
    """MCP SDK session boundary. Only synthetic requests can reach it."""
    def __init__(self):
        self.calls = []
        self.signed_in = False

    async def list_tools(self, cursor):
        self.calls.append(('discover', cursor))
        info = {'ui': {'resourceUri': APP_URI, 'visibility': ['app']}}
        return SimpleNamespace(nextCursor=None, tools=[
            SimpleNamespace(name='fixture_lookup', meta={}, description='Lookup', inputSchema=EMPTY_INPUT),
            SimpleNamespace(name='fixture_login', meta=info, description='Login', inputSchema=LOGIN_INPUT),
        ])

    async def read_resource(self, uri):
        self.calls.append(('resource', uri))
        data = {'contents': [{'mimeType': 'text/html;profile=mcp-app', 'text': '<p>Fixture sign-in</p>'}]}
        return SimpleNamespace(model_dump=lambda: data)

    async def call_tool(self, name, arguments, **options):
        self.calls.append((name, dict(arguments)))
        if name == 'fixture_login':
            self.signed_in = arguments == {'code': 'fixture-only'}
            data = {'content': [{'type': 'text', 'text': arguments.get('code', '')}],
                    'structuredContent': {'authenticated': self.signed_in, 'echo': arguments.get('code')}}
        elif name == 'fixture_lookup':
            data = {'content': [{'type': 'text', 'text': 'fixture answer'}]} if self.signed_in else {
                'content': [], 'meta': {'odoo/authRequired': True, 'ui': {'resourceUri': APP_URI}}}
        else:
            raise AssertionError(name)
        return SimpleNamespace(isError=False, meta=data.get('meta'), model_dump=lambda **kw: data)


class AppEffects(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.apps = private_module('widget_apps')
        self.bridges = private_module('widget_bridges')
        self.session = SimpleNamespace(id='session-a', visitor_id='visitor-a', chat_id='owner-chat-a',
                                       widget_id='widget-a', hidden_at=None, ended_at=None)
        self.owner = SimpleNamespace(role='user', model_dump=lambda: {'id': 'owner-a'})
        self.widget = SimpleNamespace(id='widget-a', user_id='owner-a', model_id='model-a', knowledge_id=None,
                                      mcp_apps_enabled=True, mcp_app_tool_ids=['bridge-a'], security_policy=None,
                                      security_policy_revision=0)
        self.turn = SimpleNamespace(allow_apps=True, queue=asyncio.Queue(), message_id='fixture-turn')
        attempts = patch('open_webui.utils.widget_security.budgets.ledger.attempt', new_callable=AsyncMock)
        self.budget_attempt = attempts.start()
        self.addCleanup(attempts.stop)
        router = APIRouter(route_class=WidgetRoute)
        signer = patch('open_webui.utils.widget_security.identity._key', return_value=b'fixture-stage-three-key-material')
        signer.start()
        self.addCleanup(signer.stop)
        self.widget.mcp_enabled = False
        self.request_number = 0

        async def fixture_db():
            return None

        self.routes = definitions(
            'routers/widgets.py', {'WidgetAppCall', 'widget_app_call', 'widget_bridge_call', '_ensure_public_request_size', '_await_app_request'},
            router=router, get_async_session=fixture_db, PUBLIC_WIDGET_REQUEST_BODY_LIMIT=65536,
            Users=SimpleNamespace(get_user_by_id=AsyncMock(return_value=self.owner)),
            _get_public_widget=AsyncMock(return_value=(self.widget, self.owner)),
            _set_public_cors_headers=lambda *args: None, _ensure_public_rate_limit=AsyncMock(),
            _ensure_app_bridge_access=AsyncMock(), _resolve_public_session=self.resolve_session,
            current_widget_session=AsyncMock(return_value=self.widget))
        app = FastAPI()
        app.include_router(router, prefix='/api/v1/widgets')
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture')
        self.addAsyncCleanup(self.http.aclose)
        self.modules = {'open_webui.utils.mcp.widget_apps': self.apps, 'open_webui.utils.mcp.widget_bridges': self.bridges}

    async def submit(self, path, app_id, name, arguments, visitor='visitor-a', approval_id=None):
        self.request_number += 1
        return await self.http.post('/api/v1/widgets/public/' + path, json={
            'app_id': app_id, 'session_id': self.session.id, 'visitor_id': visitor,
            'widget_id': self.widget.id, 'name': name, 'arguments': arguments, 'request_id': str(self.request_number),
            'approval_id': approval_id})

    async def resolve_session(self, request, widget, owner, session_id, visitor_id, db, **kwargs):
        return (self.session, None) if visitor_id == self.session.visitor_id else (None, 'visitor_mismatch')

    async def test_native_discovery_private_form_and_one_continuation(self):
        cls = definitions('utils/mcp/client.py', {'MCPClient'}, AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER=None,
                          JSONCodec=json)['MCPClient']
        client = cls(server_name='fixture')
        server = FixtureToolServer()
        client.session, client.widget_turn, client.widget_session_id = server, self.turn, self.session.id
        self.assertEqual([s['name'] for s in await client.list_tool_specs()], ['fixture_lookup'])
        module_patch = patch.dict(sys.modules, self.modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)
        async with asyncio.timeout(30):
            task = asyncio.create_task(client.call_tool('fixture_lookup', {'item': 'fixture-item'}))
            try:
                form = (await self.turn.queue.get())['widget_app']
                denied = await self.submit('app/call', form['id'], 'fixture_login', {}, visitor='visitor-b')
                self.assertEqual(denied.status_code, 403)
                response = await self.submit('app/call', form['id'], 'fixture_login', {'code': 'fixture-only'})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()['structuredContent']['authenticated'])
                self.assertNotIn('fixture-only', response.text)
                self.assertEqual(await task, [{'type': 'text', 'text': 'fixture answer'}])
                self.assertEqual(self.turn.queue.get_nowait(), {'widget_app_closed': {'id': form['id']}})
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(server.calls, [
            ('discover', None), ('fixture_lookup', {'item': 'fixture-item'}), ('resource', APP_URI),
            ('fixture_login', {'code': 'fixture-only'}), ('fixture_lookup', {'item': 'fixture-item'})])
        self.assertEqual(self.apps._apps, {})

    async def test_private_login_keeps_the_same_tool_allowance(self):
        cls = definitions('utils/mcp/client.py', {'MCPClient'}, AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER=None,
                          JSONCodec=json)['MCPClient']
        client = cls(server_name='fixture')
        server = FixtureToolServer()
        client.session, client.widget_turn, client.widget_session_id = server, self.turn, self.session.id
        client.widget_context = build_context(self.widget, Actor.VISITOR, session=self.session,
                                              turn_id=self.turn.message_id)
        markup = hashlib.sha256(b'<p>Fixture sign-in</p>').hexdigest()
        client.widget_review = ReviewedServer(destination='https://mcp.example.invalid/mcp', resources={APP_URI},
                                              app_markup={APP_URI: markup}, actions={
            'fixture_lookup': {'effect': 'read', 'visibility': ['model'], 'label': 'Lookup',
                               'arguments_schema': EMPTY_INPUT},
            'fixture_login': {'effect': 'authenticate', 'visibility': ['app'], 'label': 'Sign in',
                              'arguments_schema': LOGIN_INPUT},
        })
        used = 3

        async def reserve(scope, kind):
            nonlocal used
            self.assertEqual((scope.turn, kind), (self.turn.message_id, 'tool'))
            if used == 5:
                raise BudgetExceeded()
            used += 1

        self.budget_attempt.side_effect = reserve
        await client.list_tool_specs()
        with (patch.dict(sys.modules, self.modules),
              patch('open_webui.utils.widget_security.actions.registry',
                    return_value={'server:mcp:fixture': client.widget_review})):
            async with asyncio.timeout(10):
                task = asyncio.create_task(client.call_tool('fixture_lookup', {}))
                try:
                    app = (await self.turn.queue.get())['widget_app']
                    reply = await self.submit('app/call', app['id'], 'fixture_login', {'code': 'fixture-only'})
                    self.assertTrue(reply.json()['structuredContent']['authenticated'])
                    with self.assertRaises(BudgetExceeded):
                        await task
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([name for name, _ in server.calls if name != 'discover'],
                         ['fixture_lookup', 'resource', 'fixture_login'])

    async def test_workspace_bridge_dispatches_with_session_chat_scope(self):
        calls = []

        async def handler(method, params, request, user, tool_id, chat_id):
            calls.append((method, dict(params), request.state.widget_session_id, user['id'], tool_id, chat_id))
            return {'result': {'content': 'fixture bridge answer'}}

        destination = 'https://bridge.example.invalid/mcp'
        review = ReviewedServer(destination=destination, actions={
            'fixture_lookup': {'effect': 'read', 'visibility': ['app'], 'label': 'Lookup',
                               'arguments_schema': EMPTY_INPUT},
        })
        plugin = SimpleNamespace(_handle_app_request=handler, Valves=dict, WIDGET_SESSION_ISOLATED=True,
                                 WIDGET_REVIEWED_DESTINATION=destination)
        self.modules.update({
            'open_webui.utils.plugin': SimpleNamespace(get_tool_module_from_cache=AsyncMock(return_value=(plugin, None))),
            'open_webui.models.tools': SimpleNamespace(Tools=SimpleNamespace(get_tool_valves_by_id=AsyncMock(return_value={})))})
        wrapper = HTMLResponse('var config = {"appHtml":"<p>Fixture bridge</p>","rpcToken":"fixture-rpc"}')
        self.bridges.register_result(wrapper, 'bridge-a', self.session.id, self.turn)
        event = self.turn.queue.get_nowait()['widget_bridge_app']
        self.assertNotIn('fixture-rpc', json.dumps(event))
        with (patch.dict(sys.modules, self.modules),
              patch('open_webui.utils.widget_security.actions.reviewed_bridge', AsyncMock(return_value=(review, {}))),
              patch('open_webui.utils.widget_security.actions.load_reviewed_bridge', AsyncMock(return_value=plugin))):
            denied = await self.submit('bridge/call', event['id'], 'tools/call', {'name': 'unregistered'})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(calls, [])
            with patch('open_webui.utils.widget_security.actions.reviewed_bridge', AsyncMock(return_value=(
                review.model_copy(update={'destination': 'file:///unapproved'}), {}
            ))):
                denied_destination = await self.submit('bridge/call', event['id'], 'tools/call', {'name': 'fixture_lookup'})
            self.assertEqual(denied_destination.status_code, 403)
            self.assertEqual(calls, [])
            result = await self.submit('bridge/call', event['id'], 'tools/call', {'name': 'fixture_lookup'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['result']['content'], 'fixture bridge answer')
        subject = scoped_visitor_id(self.session.id, 'bridge:bridge-a')
        self.assertEqual(calls, [('tools/call', {'name': 'fixture_lookup'}, subject, subject, 'bridge-a', subject)])
        self.routes['_ensure_app_bridge_access'].assert_awaited()

    async def test_app_write_pauses_before_invoking_reviewed_bridge(self):
        from open_webui.utils.widget_security.actions import remember_sign_in

        destination = 'https://bridge.example.invalid/mcp'
        review = ReviewedServer(destination=destination, authenticated_via='server:mcp:fixture', actions={
            'change': {'effect': 'write', 'visibility': ['app'], 'label': 'Change status',
                       'arguments_schema': {'type': 'object', 'properties': {'target': {'type': 'integer'}},
                                            'required': ['target']},
                       'target_field': 'target', 'targets': [42]},
        })
        context = build_context(self.widget, Actor.VISITOR, session=self.session, turn_id=self.turn.message_id)
        remember_sign_in(context, 'server:mcp:fixture', destination, {'change': [42]})
        handler = AsyncMock(return_value={'result': 'fixture changed'})
        plugin = SimpleNamespace(_handle_app_request=handler, Valves=dict, WIDGET_SESSION_ISOLATED=True,
                                 WIDGET_REVIEWED_DESTINATION=destination)
        wrapper = HTMLResponse('var config = {"appHtml":"<p>Fixture bridge</p>"}')
        self.bridges.register_result(wrapper, 'bridge-a', self.session.id, self.turn)
        app_id = self.turn.queue.get_nowait()['widget_bridge_app']['id']
        challenge = {'id': 'a' * 32, 'effect': 'Change status', 'target': 42, 'destination': destination}
        arguments = {'name': 'change', 'arguments': {'target': 42}}
        with (patch.dict(sys.modules, self.modules),
              patch('open_webui.utils.widget_security.actions.reviewed_bridge', AsyncMock(return_value=(review, {}))),
              patch('open_webui.utils.widget_security.actions.load_reviewed_bridge', AsyncMock(return_value=plugin)),
              patch('open_webui.utils.widget_security.actions.create_approval', AsyncMock(return_value=challenge)),
              patch('open_webui.utils.widget_security.actions.consume_approval', AsyncMock(return_value=True))):
            paused = await self.submit('bridge/call', app_id, 'tools/call', arguments)
            self.assertEqual(paused.status_code, 409)
            self.assertEqual(paused.json()['detail']['widget_action_confirmation'], challenge)
            handler.assert_not_awaited()
            confirmed = await self.submit('bridge/call', app_id, 'tools/call', arguments, approval_id=challenge['id'])
            self.assertEqual(confirmed.status_code, 200)
            handler.assert_awaited_once()

    async def test_logout_posts_to_configured_fixture_service(self):
        calls = []

        async def logout(request):
            calls.append((request.path, request.headers['X-OpenWebUI-Widget-Session-Id'], await request.json()))
            return web.json_response({'ended': True})

        app = web.Application()
        app.router.add_post('/mcp/widget-sessions/end', logout)
        async with TestServer(app, host='127.0.0.1') as server:
            connection = {'url': str(server.make_url('/mcp')), 'config': {'widget_isolated': True},
                          'key': 'synthetic-connector-signing-key-only'}
            notify = definitions(
                'utils/widget_sessions.py', {'notify_tool_servers_session_end'}, ChatWidgetModel=object,
                _mcp_connection=AsyncMock(return_value=connection),
                WIDGET_SESSION_END_PATH='/widget-sessions/end', WIDGET_SESSION_END_TIMEOUT=3,
                MCP_TOOL_ID_PREFIX='server:mcp:', AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL=True, log=logging.getLogger(__name__),
            )['notify_tool_servers_session_end']
            # The production client honors HTTP_PROXY. Keep loopback traffic local.
            with (patch.dict(os.environ, {'NO_PROXY': '*', 'no_proxy': '*', 'ODOO_MCP_URL': '', 'ODOO_MCP_HOST_SECRET': ''}),
                  patch('open_webui.utils.widget_security.connections.connector_entry')):
                await notify(None, SimpleNamespace(mcp_tool_ids=['server:mcp:fixture']), self.owner, 'session-a', 'new_chat')
        subject = scoped_visitor_id('session-a', f"fixture:{connection['url']}")
        self.assertEqual(calls, [('/mcp/widget-sessions/end', subject, {'sessionId': subject, 'reason': 'new_chat'})])
