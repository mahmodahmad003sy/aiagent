"""Stage 05 authorization checks with disposable storage and fake effects."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[2]


class AuthorizationFixture(unittest.TestCase):
    def test_isolated_stage_five(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch)
            env = dict(os.environ, DATA_DIR=scratch, ENABLE_DB_MIGRATIONS='false', OFFLINE_MODE='true',
                       DATABASE_URL='sqlite:///' + (path / 'fixture.db').as_posix(),
                       WEBUI_SECRET_KEY='synthetic-stage-five-key', PYTHONPATH=str(ROOT / 'backend'),
                       OLLAMA_BASE_URL='http://fixture.invalid',
                       ANONYMIZED_TELEMETRY='false', DO_NOT_TRACK='1', USE_SLIM_DOCKER='true')
            subprocess.run([sys.executable, __file__, '--fixture'], env=env, cwd=scratch, timeout=180, check=True)


class EffectCases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from open_webui.internal.db import async_engine
        from open_webui.models.chat_widgets import WidgetActionApproval
        from open_webui.utils.widget_security import actions
        from open_webui.utils.widget_security.context import Actor, build_context

        async with async_engine.begin() as conn:
            await conn.run_sync(WidgetActionApproval.__table__.create, checkfirst=True)
        self.addAsyncCleanup(async_engine.dispose)
        widget = SimpleNamespace(id='widget', user_id='owner', model_id='model', knowledge_id=None,
                                 security_policy=None, security_policy_revision=5)
        session = SimpleNamespace(id='session', visitor_id='visitor', widget_id=widget.id)
        self.visitor = build_context(widget, Actor.VISITOR, session=session, turn_id='turn')
        self.owner = build_context(widget, Actor.OWNER, user=SimpleNamespace(id='owner', role='user'))
        self.schema = {'type': 'object', 'properties': {'record': {'type': 'integer'}}, 'required': ['record']}
        self.review = actions.ReviewedServer(destination='https://service.example.invalid/mcp', actions={
            'change': {'effect': 'write', 'visibility': ['model', 'app'], 'label': 'Change status',
                       'arguments_schema': self.schema, 'target_field': 'record', 'targets': [1, 2, 3, 4]},
        })
        self.actions = actions
        actions.remember_sign_in(self.visitor, 'server:mcp:fixture', self.review.destination, {'change': [1, 2, 3, 4]})
        self.effect = AsyncMock()
        self.current = AsyncMock(return_value=True)

    async def request(self, channel, record=1, **options):
        await self.actions.authorize_action(
            self.visitor, 'server:mcp:fixture', self.review, 'change', channel, self.schema, {'record': record},
            current_access=self.current, classifier={'outcome': 'allow'}, **options,
        )
        await self.effect(record)

    async def challenge(self, record=1):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as raised:
            await self.request('app', record)
        self.assertEqual(raised.exception.status_code, 409)
        return raised.exception.detail['widget_action_confirmation']

    async def test_s05_01_fetch_probe_redirect_and_browser_recheck_destination(self):
        from fastapi import HTTPException
        from open_webui.utils.widget_crawl_fetch import CrawlFetcher
        from open_webui.utils.widget_crawl_render import CrawlRenderer
        from open_webui.utils.widget_security.connections import effect_context, connector_entry

        contacted = []
        public = 'https://public.example.invalid'
        denied = 'https://other.example.invalid'

        class FakeResponse:
            status = 302
            headers = {'Location': denied + '/file'}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

        def fake_request(method, url, **kwargs):
            contacted.append((method, url))
            self.assertFalse(kwargs['allow_redirects'])
            return FakeResponse()

        fetcher = CrawlFetcher(1)
        fetcher.session = SimpleNamespace(request=fake_request)
        renderer = CrawlRenderer(1)
        route = SimpleNamespace(
            request=SimpleNamespace(resource_type='script', url=denied + '/script.js', method='GET'),
            abort=AsyncMock(), fulfill=AsyncMock(),
        )
        token = effect_context.set(self.owner)
        try:
            with (patch.dict(os.environ, {'WIDGET_CRAWL_ALLOWED_ORIGINS': public}),
                  patch('open_webui.retrieval.web.utils.resolve_hostname', return_value=(['93.184.216.34'], [])),
                  patch('open_webui.utils.widget_crawl_fetch.validate_url')):
                direct = await fetcher._fetch_once(denied + '/file', method='HEAD')
                redirect = await fetcher._fetch_once(public + '/file', method='HEAD')
                await renderer._intercept(route, [0])
            self.assertEqual((direct.status, redirect.status), ('blocked', 'blocked'))
            self.assertEqual(contacted, [('HEAD', public + '/file')])
            route.abort.assert_awaited_once()
            route.fulfill.assert_not_awaited()
            with self.assertRaises(HTTPException):
                connector_entry(self.visitor, 'fixture', denied + '/mcp', {'server:mcp:fixture': self.review})
        finally:
            effect_context.reset(token)

    async def test_s05_01_connector_credentials_require_the_reviewed_endpoint(self):
        import httpx
        from open_webui.utils.mcp.client import WidgetConnectorAuth

        credentials = AsyncMock(return_value={'Authorization': 'fixture-only'})
        auth = WidgetConnectorAuth(credentials, self.review.destination)
        request = httpx.Request('POST', 'https://different.example.invalid/mcp')
        with self.assertRaises(httpx.RequestError):
            await anext(auth.async_auth_flow(request))
        credentials.assert_not_awaited()
        self.assertNotIn('Authorization', request.headers)

    async def test_s05_02_model_and_app_wait_for_host_confirmation(self):
        from fastapi import HTTPException

        app_challenge = await self.challenge()
        self.assertEqual((app_challenge['effect'], app_challenge['target']), ('Change status', 1))
        with self.assertRaises(HTTPException):
            await self.request('app', approval_id=app_challenge['id'])
        turn = SimpleNamespace(allow_apps=True, queue=asyncio.Queue())
        task = asyncio.create_task(self.request('model', 2, turn=turn))
        try:
            event = (await asyncio.wait_for(turn.queue.get(), 5))['widget_action_confirmation']
            self.effect.assert_not_awaited()
            self.assertFalse(task.done())
            await self.actions.approve(self.visitor, event['id'], True)
            await asyncio.wait_for(task, 5)
            self.effect.assert_awaited_once_with(2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_s05_03_changed_arguments_and_concurrent_replay(self):
        from fastapi import HTTPException

        stale = await self.challenge(3)
        with patch.object(self.actions.time, 'time', return_value=self.actions.time.time() + self.actions.APPROVAL_SECONDS):
            with self.assertRaises(HTTPException):
                await self.actions.approve(self.visitor, stale['id'], True)
            with self.assertRaises(HTTPException):
                await self.request('app', 3, approval_id=stale['id'])
        self.effect.assert_not_awaited()
        challenge = await self.challenge()
        await self.actions.approve(self.visitor, challenge['id'], True)
        with self.assertRaises(HTTPException):
            await self.request('app', 3, approval_id=challenge['id'])
        self.effect.assert_not_awaited()
        results = await asyncio.gather(*[self.request('app', approval_id=challenge['id']) for _ in range(2)],
                                       return_exceptions=True)
        self.assertEqual(sum(isinstance(item, HTTPException) for item in results), 1)
        self.effect.assert_awaited_once_with(1)
        repeated = await self.challenge()
        await self.actions.approve(self.visitor, repeated['id'], True)
        with self.assertRaises(HTTPException):
            await self.request('app', approval_id=repeated['id'])

    async def test_s05_05_revoked_action_and_unreviewed_tools(self):
        from fastapi import HTTPException

        challenge = await self.challenge(4)
        await self.actions.approve(self.visitor, challenge['id'], True)
        self.current.return_value = False
        with self.assertRaises(HTTPException):
            await self.request('app', 4, approval_id=challenge['id'])
        self.current.return_value = True
        turn = SimpleNamespace(allow_apps=True, queue=asyncio.Queue())
        pending = asyncio.create_task(self.request('model', 3, turn=turn))
        try:
            event = (await asyncio.wait_for(turn.queue.get(), 5))['widget_action_confirmation']
            self.current.return_value = False
            await self.actions.approve(self.visitor, event['id'], True)
            with self.assertRaises(HTTPException):
                await asyncio.wait_for(pending, 5)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        self.current.return_value = True
        for name, channel, schema in (
            ('unregistered', 'app', self.schema),
            ('change', 'model', {'type': 'object'}),
        ):
            with self.assertRaises(HTTPException):
                await self.actions.authorize_action(
                    self.visitor, 'server:mcp:fixture', self.review, name, channel, schema, {},
                    current_access=self.current, classifier={'outcome': 'allow'},
                )
        self.review.actions['change'].visibility = {'app'}
        with self.assertRaises(HTTPException):
            await self.request('model')
        self.actions.remember_sign_in(self.visitor, 'server:mcp:fixture', self.review.destination, {'change': [1]})
        with self.assertRaises(HTTPException):
            await self.request('app', 4)
        self.effect.assert_not_awaited()


if __name__ == '__main__' and sys.argv[1:] == ['--fixture']:
    def reject_network(event, arguments):
        if event == 'socket.connect':
            address = arguments[1]
            # Windows asyncio creates an internal loopback socket pair for each test loop.
            if isinstance(address, tuple) and address[0] in {'127.0.0.1', '::1'}:
                return
            raise AssertionError('Use the Stage 05 fake transport')
        if event == 'socket.getaddrinfo':
            raise AssertionError('Use the Stage 05 fake transport')

    sys.addaudithook(reject_network)
    unittest.main(argv=[sys.argv[0], 'EffectCases'])
else:
    del EffectCases
