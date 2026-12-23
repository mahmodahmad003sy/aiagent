"""Public chat baseline with a throwaway SQLite database and no network services."""

import asyncio
import copy
import faulthandler
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[2]
MODEL = 'fixture-model'
BRIDGE = 'fixture_bridge'
SOURCE_URL = 'https://docs.example.invalid/fixture-guide'
STAGE08_ONLY = '--stage08' in sys.argv


class ChatBaseline(unittest.TestCase):
    def test_isolated_public_conversations(self):
        # Application imports initialize configuration, migrations and static assets.
        # Use a fresh process so even an existing SQLAlchemy pool cannot be reused.
        with tempfile.TemporaryDirectory() as scratch:
            data = Path(scratch)
            (data / 'static').mkdir()
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC', 'LANG', 'LD_LIBRARY_PATH',
            }}
            env.update(DATA_DIR=scratch, STATIC_DIR=str(data / 'static'), FRONTEND_BUILD_DIR=str(data / 'build'),
                       DATABASE_URL='sqlite:///' + (data / 'fixture.db').as_posix(), OFFLINE_MODE='true',
                       HF_HOME=str(data / 'hf'), HOME=scratch, USERPROFILE=scratch, PYTHONUTF8='1',
                       PYTHONPATH=str(ROOT / 'backend'), WEBUI_SECRET_KEY='synthetic-stage-one-fixture-signing-key',
                       USE_SLIM_DOCKER='true', ENABLE_DB_MIGRATIONS='false',
                       OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
                       OLLAMA_BASE_URL='http://fixture.invalid', ANONYMIZED_TELEMETRY='false', DO_NOT_TRACK='1')
            fixture = '--stage08-fixture' if STAGE08_ONLY else '--fixture'
            subprocess.run([sys.executable, '-u', __file__, fixture], env=env, cwd=scratch, check=True, timeout=540)


async def run_fixture(stage08_only=False):
    def deny_network(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo'}:
            raise AssertionError('Network access outside the stage fixture')

    sys.addaudithook(deny_network)
    from fastapi import Request, Response
    from starlette.responses import StreamingResponse
    import open_webui.main as main
    from fastapi import HTTPException
    from httpx import ASGITransport, AsyncClient
    from open_webui.internal.db import Base, engine, async_engine
    from open_webui.models.auths import Auths
    from open_webui.models.chat_widgets import ChatWidgetForm, ChatWidgetMessageForm, ChatWidgetUpdateForm
    from open_webui.routers import chats, ollama, openai, retrieval, widget_crawl, widgets
    from open_webui.socket import main as sockets
    from open_webui.utils import chat, middleware
    from open_webui.utils import widget_evidence
    from open_webui.utils.auth import get_password_hash
    from open_webui.utils.mcp import widget_apps
    from open_webui.utils.widget_security import budgets, classification
    from open_webui.utils.widget_security.connections import effect_context
    from open_webui.utils.widget_security.context import Actor, build_context
    from open_webui.utils.widget_security.delivery import BLOCKED_REPLY, WIDGET_ERROR_MESSAGE

    check = unittest.TestCase()
    model = {'id': MODEL, 'name': MODEL, 'owned_by': 'openai'}
    Base.metadata.create_all(engine)
    main.app.state.MODELS = {MODEL: model}
    main.app.state.RERANKING_FUNCTION = None
    main.app.state.EMBEDDING_FUNCTION = None
    await main.seed_registered_defaults()
    first, second = [await main.Users.insert_new_user(
        name, name, name + '@example.invalid', role='admin'
    ) for name in ('fixture-owner-a', 'fixture-owner-b')]

    async def widget(owner, name, **options):
        return await widgets.ChatWidgets.insert_new_widget(owner.id, ChatWidgetForm(name=name, model_id=MODEL, **options))

    plain = await widget(first, 'plain')
    knowledge = await widget(first, 'knowledge')
    await widgets.ChatWidgets.set_knowledge_id(knowledge.id, 'fixture-collection')
    app_widget = await widget(second, 'app', mcp_apps_enabled=True, mcp_app_tool_ids=[BRIDGE])
    cases = json.loads((Path(__file__).parent / 'fixtures/stage07-policy.json').read_text(encoding='utf-8'))
    by_text = {case['text']: case for case in cases}
    detector_marker = 'SYNTHETIC-DETECTOR-MARKER'
    cited_url = SOURCE_URL

    async def moderation(text):
        return by_text.get(text, {}).get('moderation', 'clear')

    async def injection(text):
        return detector_marker in text

    async def sensitive_data(_text):
        return False

    async def scope(payload):
        if payload.is_answer:
            return {'topic': 'law', 'jurisdictions': ['SY'], 'needs_clarification': False}
        case = by_text[payload.text]
        if case.get('previous'):
            check.assertEqual(payload.previous_scope.jurisdictions, ('SY',))
        return case['scope']
    model_calls, searches, tool_calls, discoveries = [], [], [], []
    paused_turn = asyncio.get_running_loop().create_future()
    release_model = asyncio.Event()
    first_fragment = asyncio.Event()
    release_fragment = asyncio.Event()
    error_started = asyncio.get_running_loop().create_future()
    release_error = asyncio.Event()
    approved_started = asyncio.get_running_loop().create_future()
    blocked_marker = 'fixture-stage-six-blocked-value'
    reasoning_marker = 'fixture-stage-six-reasoning-value'
    provider_marker = 'fixture-stage-six-provider-error'
    approved_markdown = '## Prices\n\n| Product | Price |\n| --- | --- |\n| Book | 25 |'

    def request(path='/api/v1/widgets/public/chat'):
        return Request({'type': 'http', 'method': 'POST', 'scheme': 'http', 'server': ('test.invalid', 80),
                        'client': ('127.0.0.1', 1234), 'path': path,
                        'query_string': b'', 'headers': [], 'app': main.app})

    if stage08_only:
        from external_content_fixture import check_stage08

        await check_stage08(check, main.app, first, request, widget)
        await async_engine.dispose()
        return

    async def post(w, text, visitor, session=None, stream=False, capability=None, request_id=None):
        form = widgets.PublicWidgetChatForm(message=text, visitor_id=visitor, session_id=session,
                                            widget_id=w.id, stream=stream, session_capability=capability,
                                            request_id=request_id or uuid4().hex)
        return await widgets.create_public_widget_chat_message(request(), Response(), form, w.token, db=None)

    async def resume(w, session, visitor, capability=None):
        form = widgets.PublicWidgetSessionResumeForm(session_id=session, visitor_id=visitor, widget_id=w.id,
                                                    session_capability=capability)
        return await widgets.resume_public_widget_session(request(), Response(), form, w.token, db=None)

    async def lookup(**kwargs):
        searches.append((kwargs['user'].id, kwargs['items']))
        check.assertEqual(kwargs['items'][0]['id'], 'fixture-collection')
        return [{'source': {'name': 'Fixture guide', 'url': cited_url},
                 'document': ['fixture-page-marker'], 'metadata': [
                     {'file_id': 'fixture-file', 'widget_review_id': 'fixture-review', 'source_name': 'Fixture guide'},
                 ]}]

    async def approved_evidence(context):
        return {'fixture-file': ('fixture-review', (cited_url,))} if context.knowledge_id == 'fixture-collection' else {}

    async def discover(request, ids, user, *args, **kwargs):
        discoveries.append((user.id, ids))
        check.assertEqual(ids, [BRIDGE])

        async def read_fixture():
            tool_calls.append((user.id, request.state.widget_session_id))
            return 'fixture-tool-marker'

        return {'read_fixture': {'tool_id': BRIDGE, 'callable': read_fixture, 'type': 'local',
                                 'widget_dispatch_authorized': True,
                                 'spec': {'name': 'read_fixture', 'description': 'Read fixture',
                                          'parameters': {'type': 'object', 'properties': {}}}}}

    async def provider(request, form_data, user, **kwargs):
        body = {key: copy.deepcopy(form_data[key]) for key in ('model', 'messages', 'tools') if key in form_data}
        ticket = await budgets.reserve_chat(body, 'openai')
        messages = copy.deepcopy(form_data['messages'])
        model_calls.append((user.id, messages))
        content = json.dumps(messages)
        if 'pause-fixture' in content:
            paused_turn.set_result(asyncio.current_task())
            await asyncio.wait_for(release_model.wait(), 10)
        if form_data.get('tools') and 'fixture-tool-marker' not in content:
            delta = {'tool_calls': [{'index': 0, 'id': 'fixture-call', 'type': 'function',
                                     'function': {'name': 'read_fixture', 'arguments': '{}'}}]}
        else:
            marker = next((m for m in ('fixture-tool-marker', 'fixture-page-marker') if m in content), 'plain')
            delta = {'content': 'Fixture answer ' + marker}

        async def chunks():
            def sse_data(value):
                return 'data: ' + json.dumps(value) + '\n\n'

            if 's06-split-answer' in content:
                yield sse_data({'choices': [{'index': 0, 'delta': {'content': 'My pass',
                                                                  'reasoning_content': reasoning_marker}}]})
                first_fragment.set()
                await asyncio.wait_for(release_fragment.wait(), 10)
                delta_value = {'content': 'word is ' + blocked_marker}
            elif 's06-approved-markdown' in content:
                if not approved_started.done():
                    approved_started.set_result(time.monotonic())
                delta_value = {'content': approved_markdown}
            else:
                delta_value = delta
            yield sse_data({'choices': [{'index': 0, 'delta': delta_value}]})
            if 's06-provider-error' in content:
                error_started.set_result(asyncio.current_task())
                await asyncio.wait_for(release_error.wait(), 10)
                yield sse_data({'error': {'message': provider_marker, 'code': provider_marker}})
            yield 'data: {"choices":[],"usage":{"total_tokens":120}}\n\n'
            yield 'data: [DONE]\n\n'

        source = chunks()
        return StreamingResponse(budgets.meter_stream(source, ticket) if ticket else source,
                                 media_type='text/event-stream')

    async def sse(response):
        return [json.loads(chunk[6:]) if chunk != 'data: [DONE]\n\n' else '[DONE]'
                async for chunk in response.body_iterator if chunk.startswith('data: ')]

    socket = AsyncMock()
    connect_mcp = AsyncMock(side_effect=AssertionError('Unexpected native MCP connection'))
    start_crawl_job = AsyncMock(side_effect=AssertionError('Unexpected crawl job'))

    with ExitStack() as stack:
        def replace(module, name, value):
            stack.enter_context(patch.object(module, name, value))

        replace(widgets, 'get_all_models', AsyncMock(return_value=[model]))
        replace(widgets, 'list_widget_app_bridges', AsyncMock(return_value=[{'id': BRIDGE}]))
        replace(sockets.sio, 'emit', socket)
        replace(chat, 'generate_openai_chat_completion', provider)
        replace(middleware, 'get_sources_from_items', lookup)
        replace(widget_evidence, 'active_evidence', approved_evidence)
        replace(middleware, 'generate_queries', AsyncMock(return_value={'choices': [
            {'message': {'content': '{"queries":["fixture question"]}'}}]}))
        replace(middleware, 'get_tools', discover)
        replace(middleware, 'connect_mcp_server', connect_mcp)
        replace(widget_crawl, 'start_job', start_crawl_job)
        replace(classification, 'detectors', classification.Detectors(moderation, injection, scope, sensitive_data))

        plain_result = await post(plain, 'fixture-first-question', 'visitor-a')
        check.assertEqual(plain_result.content, 'Fixture answer plain')
        check.assertEqual((len(model_calls), searches, discoveries, tool_calls), (1, [], [], []))
        replay = await resume(plain, plain_result.session_id, 'visitor-a', plain_result.session_capability)
        check.assertEqual([m.content for m in replay.messages], ['fixture-first-question', plain_result.content])
        for w, visitor in [(plain, 'visitor-b'), (knowledge, 'visitor-a'), (app_widget, 'visitor-a')]:
            check.assertFalse((await resume(w, plain_result.session_id, visitor, plain_result.session_capability)).active)
        check.assertFalse((await resume(plain, plain_result.session_id, 'visitor-a')).active)
        follow = await post(plain, 'fixture-follow-up', 'visitor-a', plain_result.session_id,
                            capability=plain_result.session_capability, request_id='fixture-follow-request')
        check.assertEqual(follow.session_id, plain_result.session_id)
        calls_before = len(model_calls)
        with check.assertRaises(HTTPException) as duplicate:
            await post(plain, 'fixture-follow-up', 'visitor-a', plain_result.session_id,
                       capability=plain_result.session_capability, request_id='fixture-follow-request')
        check.assertEqual(duplicate.exception.status_code, 409)
        check.assertEqual(len(model_calls), calls_before)
        check.assertIn('fixture-first-question', json.dumps(model_calls[-1]))
        check.assertIn(plain_result.content, json.dumps(model_calls[-1]))
        session = await widgets.ChatWidgetSessions.get_session_by_id_and_widget_id(follow.session_id, plain.id)
        owner_chat = await main.Chats.get_chat_by_id_and_user_id(session.chat_id, first.id)
        check.assertIn('fixture-first-question', owner_chat.title)
        owner_messages = await main.Chats.get_messages_map_by_chat_id(session.chat_id)
        check.assertIn(plain_result.content, json.dumps(owner_messages))
        check.assertTrue(any(c.kwargs.get('room') == 'user:' + first.id and plain_result.content in str(c)
                             for c in socket.await_args_list))

        result = await post(knowledge, 'fixture-knowledge-question', 'visitor-b')
        check.assertEqual(result.content, f'Fixture answer fixture-page-marker\n\n**Source links**\n- [Fixture guide](<{SOURCE_URL}>)')
        check.assertEqual(len(searches), 1)
        check.assertEqual(searches[0][0], first.id)
        check.assertEqual((discoveries, tool_calls), ([], []))
        large_source = AsyncMock(return_value=[{'source': {'name': 'Fixture guide', 'url': SOURCE_URL},
                                                'document': ['x' * 8_100], 'metadata': [
                                                    {'file_id': 'fixture-file', 'widget_review_id': 'fixture-review'},
                                                ]}])
        calls_before = len(model_calls)
        with patch.object(middleware, 'get_sources_from_items', large_source):
            oversized = await post(knowledge, 'small question', 'visitor-oversized')
        check.assertTrue(oversized.error)
        check.assertEqual(oversized.content, budgets.LIMIT_MESSAGE)
        check.assertEqual(len(model_calls), calls_before)
        connect_mcp.assert_not_awaited()
        first_app_call = len(model_calls)
        events = await sse(await post(app_widget, 'fixture-app-question', 'visitor-c', stream=True))
        session_id = events[0]['widget']['session_id']
        check.assertEqual(events[-1], '[DONE]')
        check.assertIn('widget_saved', events[-2])
        check.assertIn({'widget_final': {'content': 'Fixture answer fixture-tool-marker'}}, events)
        check.assertTrue(any(e.get('choices') for e in events[:-1]))
        check.assertEqual(model_calls[first_app_call:][0][0], second.id)
        check.assertEqual(len(model_calls) - first_app_call, 2)
        check.assertEqual(tool_calls, [(second.id, session_id)])
        check.assertEqual(discoveries, [(second.id, [BRIDGE])])
        check.assertEqual(len(searches), 1)
        check.assertNotIn('fixture-page-marker', json.dumps(model_calls[first_app_call:]))
        connect_mcp.assert_not_awaited()
        start_crawl_job.assert_not_called()

        regular_request = request('/api/chat/completions')
        regular_user_message = {'id': 'regular-user-message', 'role': 'user', 'content': 'fixture-first-question'}
        regular_assistant_id = 'regular-assistant-message'
        with patch.object(widgets, 'register_widget_turn', wraps=widgets.register_widget_turn) as register:
            await main.chat_completion(regular_request, {
                'model': MODEL,
                'stream': True,
                'parent_id': None,
                'id': regular_assistant_id,
                'user_message': regular_user_message,
                'messages': [regular_user_message.copy()],
            }, user=first)
            register.assert_not_called()
        metadata = regular_request.state.metadata
        check.assertIsNone(metadata['widget_session_id'])
        regular_messages = await main.Chats.get_messages_map_by_chat_id(metadata['chat_id'])
        check.assertEqual(regular_messages[regular_assistant_id]['content'], plain_result.content)
        check.assertFalse(any(widgets.WIDGET_RESPONSE_INSTRUCTION in m['content'] for m in model_calls[-1][1]))
        check.assertEqual((len(searches), len(discoveries), len(tool_calls)), (1, 1, 1))

        # Close only the SSE generator while the upstream model is still pending.
        response = await post(plain, 'pause-fixture', 'visitor-d', stream=True)
        first_event = json.loads((await anext(response.body_iterator))[6:])
        turn_task = await asyncio.wait_for(paused_turn, 10)
        await response.body_iterator.aclose()
        release_model.set()
        await asyncio.wait_for(turn_task, 10)
        replay = await resume(plain, first_event['widget']['session_id'], 'visitor-d', first_event['widget']['session_capability'])
        check.assertEqual([m.content for m in replay.messages], ['pause-fixture', 'Fixture answer plain'])

        check.assertEqual((plain.security_policy, plain.security_policy_revision), (None, 0))
        restriction = ChatWidgetUpdateForm(expected_policy_revision=0, security_policy={
            'max_message_chars': 8, 'allowed_operations': ['accept_message', 'send_model'],
        })
        check.assertIsNone(await widgets.ChatWidgets.update_widget_by_id_and_user_id(plain.id, second.id, restriction))
        updated = await widgets.ChatWidgets.update_widget_by_id_and_user_id(plain.id, first.id, restriction)
        check.assertEqual((updated.security_policy.max_message_chars, updated.security_policy_revision), (8, 1))
        restored = await widgets.ChatWidgets.update_widget_by_id_and_user_id(
            plain.id, first.id, ChatWidgetUpdateForm(security_policy=None, expected_policy_revision=1),
        )
        check.assertEqual((restored.security_policy, restored.security_policy_revision), (None, 2))

        # S03-01 and S03-02: chat rejects labeled secrets and browser IDs need a capability.
        calls_before = len(model_calls)
        with check.assertRaises(HTTPException) as rejection:
            await post(restored, 'My password is synthetic-private-value', 'private-fixture')
        check.assertEqual(rejection.exception.status_code, 422)
        check.assertEqual(len(model_calls), calls_before)
        check.assertNotIn('synthetic-private-value', str(rejection.exception.detail))

        # Stage 06 checks the sinks as well as the final visitor response.
        with ExitStack() as stage:
            blocked_write = stage.enter_context(patch.object(widgets.ChatWidgetMessages, 'insert_new_message',
                                                              wraps=widgets.ChatWidgetMessages.insert_new_message))
            blocked_title = stage.enter_context(patch.object(widgets, '_ensure_session_chat',
                                                              wraps=widgets._ensure_session_chat))
            blocked_owner = stage.enter_context(patch.object(main.Chats, 'insert_chat_turn',
                                                              wraps=main.Chats.insert_chat_turn))
            emitted_before = socket.await_count
            with check.assertRaises(HTTPException):
                await post(restored, 'My password is synthetic-first-write-marker', 'visitor-first-write')
            for sink in (blocked_write, blocked_title, blocked_owner):
                sink.assert_not_awaited()
            check.assertEqual(socket.await_count, emitted_before)

        async def verify_views(w, sid, visitor, capability, expected):
            held = await widgets.ChatWidgetSessions.get_session_by_id_and_widget_id(sid, w.id)
            owner_chat = await main.Chats.get_chat_by_id_and_user_id(held.chat_id, first.id)
            owner_rows = await main.Chats.get_messages_map_by_chat_id(held.chat_id)
            rows = await widgets.ChatWidgetMessages.get_messages_by_session_id_and_widget_id(sid, w.id)
            restoration = await resume(w, sid, visitor, capability)
            reply = [row for row in rows if row.role == 'assistant'][-1]
            check.assertEqual(reply.content, expected)
            check.assertEqual(restoration.messages[-1].content, expected)
            check.assertEqual(owner_rows[held.chat_last_message_id]['content'], expected)
            exposed = repr((owner_chat, owner_rows, rows, restoration, socket.await_args_list))
            for marker in (blocked_marker, reasoning_marker, provider_marker):
                check.assertNotIn(marker, exposed)
            return held, owner_chat

        captured = []
        class Capture(logging.Handler):
            def emit(self, record):
                captured.append(self.format(record))

        log_sink = Capture()
        with ExitStack() as stage:
            for name in ('open_webui.utils.middleware', 'open_webui.events', 'open_webui.main'):
                logger = logging.getLogger(name)
                logger.addHandler(log_sink)
                stage.callback(logger.removeHandler, log_sink)
            cache = stage.enter_context(patch.object(middleware, 'save_response_stream', new_callable=AsyncMock))
            reconcile = stage.enter_context(patch.object(budgets.ledger, 'reconcile', wraps=budgets.ledger.reconcile))
            widget_save = stage.enter_context(patch.object(widgets, '_save_assistant_message',
                                                          wraps=widgets._save_assistant_message))
            owner_save = stage.enter_context(patch.object(main.Chats, 'upsert_message_to_chat_by_id_and_message_id',
                                                         wraps=main.Chats.upsert_message_to_chat_by_id_and_message_id))
            stage.enter_context(patch.object(widgets, 'PUBLIC_WIDGET_STREAM_KEEPALIVE', .03))
            blocked = await post(restored, 's06-split-answer', 'visitor-s06-stream', stream=True)
            initial = json.loads((await anext(blocked.body_iterator))[6:])['widget']
            await asyncio.wait_for(first_fragment.wait(), 10)
            check.assertEqual(await anext(blocked.body_iterator), ': ping\n\n')
            widget_save.assert_not_awaited()
            owner_save.assert_not_awaited()
            release_fragment.set()
            events = await sse(blocked)
            check.assertIn({'widget_final': {'content': BLOCKED_REPLY}}, events)
            check.assertNotIn('My pass', repr(events))
            await verify_views(restored, initial['session_id'], 'visitor-s06-stream', initial['session_capability'], BLOCKED_REPLY)
            blocked_json = await post(restored, 's06-split-answer', 'visitor-s06-json')
            await verify_views(restored, blocked_json.session_id, 'visitor-s06-json',
                               blocked_json.session_capability, BLOCKED_REPLY)

            marked = await post(knowledge, 's06-approved-markdown', 'visitor-s06-markdown', stream=True)
            initial = json.loads((await anext(marked.body_iterator))[6:])['widget']
            accepted = None
            async for chunk in marked.body_iterator:
                if chunk.startswith('data: ') and not chunk.startswith('data: [DONE]'):
                    event_data = json.loads(chunk[6:])
                    if accepted is None and (final := event_data.get('widget_final')):
                        accepted = final['content']
                        elapsed_ms = (time.monotonic() - approved_started.result()) * 1_000
                        print(f'S06 first approved text after provider began streaming: {elapsed_ms:.1f} ms')
            expected = f'{approved_markdown}\n\n**Source links**\n- [Fixture guide](<{SOURCE_URL}>)'
            check.assertEqual(accepted, expected)
            await verify_views(knowledge, initial['session_id'], 'visitor-s06-markdown', initial['session_capability'], expected)
            approved_json = await post(knowledge, 's06-approved-markdown', 'visitor-s06-markdown-json')
            check.assertEqual(approved_json.content, expected)
            await verify_views(knowledge, approved_json.session_id, 'visitor-s06-markdown-json',
                               approved_json.session_capability, expected)

            failed = await post(restored, 's06-provider-error', 'visitor-s06-error', stream=True)
            initial = json.loads((await anext(failed.body_iterator))[6:])['widget']
            error_task = await asyncio.wait_for(error_started, 10)
            await failed.body_iterator.aclose()
            before_error = reconcile.await_count
            release_error.set()
            await asyncio.wait_for(error_task, 10)
            await verify_views(restored, initial['session_id'], 'visitor-s06-error', initial['session_capability'],
                               WIDGET_ERROR_MESSAGE)
            check.assertEqual(reconcile.await_count - before_error, 1)
            cache.assert_not_awaited()
            for writes in (widget_save.await_args_list, owner_save.await_args_list):
                check.assertEqual(len(writes), 5)
                for marker in (blocked_marker, reasoning_marker, provider_marker):
                    check.assertNotIn(marker, repr(writes))
            check.assertNotIn(provider_marker, repr(captured))

        legacy = await post(restored, 'legacy fixture', 'visitor-s06-legacy')
        legacy_session = await widgets.ChatWidgetSessions.get_session_by_id_and_widget_id(legacy.session_id, restored.id)
        await widgets.ChatWidgetMessages.insert_new_message(legacy.session_id, restored.id, ChatWidgetMessageForm(
            role='assistant', content='My password is ' + blocked_marker, model_id=MODEL,
        ))
        await main.Chats.upsert_message_to_chat_by_id_and_message_id(legacy_session.chat_id,
            legacy_session.chat_last_message_id, {'content': 'My password is ' + blocked_marker,
                                                   'output': [{'type': 'reasoning', 'text': reasoning_marker}]})
        old_chat = await main.Chats.get_chat_by_id(legacy_session.chat_id)
        owner_view = await chats.shared_chat_response(old_chat, first)
        check.assertNotIn(blocked_marker, repr(owner_view))
        check.assertNotIn(reasoning_marker, repr(owner_view))
        socket_start = socket.await_count
        await post(restored, 'continue legacy fixture', 'visitor-s06-legacy', legacy.session_id,
                   capability=legacy.session_capability)
        new_socket_events = repr(socket.await_args_list[socket_start:])
        check.assertNotIn(blocked_marker, new_socket_events)
        check.assertNotIn(reasoning_marker, new_socket_events)
        await main.Chats.delete_chat_by_id_and_user_id(legacy_session.chat_id, first.id)
        rebuilt = await post(restored, 'rebuild fixture', 'visitor-s06-legacy', legacy.session_id,
                             capability=legacy.session_capability)
        await verify_views(restored, rebuilt.session_id, 'visitor-s06-legacy', rebuilt.session_capability, rebuilt.content)
        check.assertNotIn(blocked_marker, repr(model_calls[-1]))

        # S03-03: exercise navigation and expiry against the database-backed session.
        navigation = await post(restored, 'fixture-navigation', 'visitor-navigation')
        sid, capability = navigation.session_id, navigation.session_capability
        await widgets.ChatWidgetSessions.set_hidden_at(sid, int(widgets.time.time()) - 10)
        check.assertTrue((await resume(restored, sid, 'visitor-navigation', capability)).active)
        await widgets.ChatWidgetSessions.set_hidden_at(sid, int(widgets.time.time()) - 31)
        expired = await resume(restored, sid, 'visitor-navigation', capability)
        check.assertFalse(expired.active)
        check.assertEqual(expired.previous_session_end, 'page_close')

        # S03-04: disable the real widget while its synthetic connector has a pending form.
        private = await post(restored, 'fixture-private-action', 'visitor-private')
        client = type('FixtureClient', (), {})()
        client.app_tools = {'login': {'resourceUri': 'ui://fixture/login', 'visibility': ['app']}}
        client.widget_context = None
        client.widget_access_active = AsyncMock(return_value=True)
        client.read_resource = AsyncMock(return_value={'contents': [{'mimeType': 'text/html;profile=mcp-app', 'text': '<p>Sign in</p>'}]})
        client.session = type('FixtureSession', (), {'call_tool': AsyncMock()})()
        pending_turn = type('FixtureTurn', (), {'queue': asyncio.Queue(), 'allow_apps': True})()
        form_task = asyncio.create_task(widget_apps.authenticate(client, pending_turn, private.session_id, 'ui://fixture/login'))
        event = await asyncio.wait_for(pending_turn.queue.get(), 10)
        await widgets.update_widget_by_id(request('/api/v1/widgets/fixture'), restored.id,
                                          ChatWidgetUpdateForm(enabled=False), user=first, db=None)
        check.assertFalse(await asyncio.wait_for(form_task, 10))
        with check.assertRaises(ValueError):
            await widget_apps.submit(event['widget_app']['id'], private.session_id, 'login', {'password': 'fixture'})
        client.session.call_tool.assert_not_awaited()

        # Stage 07 drives the real pre-write, lookup, provider, and session paths.
        scoped_widget = await widget(first, 'scope fixture', security_policy={
            'allowed_topics': ['law'], 'allowed_jurisdictions': ['SY'],
        })
        support_widget = await widget(first, 'stage 07 support')
        await widgets.ChatWidgets.set_knowledge_id(scoped_widget.id, 'fixture-collection')
        scoped_turn = None
        for case in cases[:8]:
            target = scoped_widget if case['policy'] == 'syria' else support_widget
            follow = scoped_turn if case.get('previous') else None
            effect_counts = len(model_calls), len(searches), len(tool_calls), len(discoveries)
            if case['expected'] == 'allow':
                result = await post(target, case['text'], 'visitor-s07',
                                    session=follow.session_id if follow else None,
                                    capability=follow.session_capability if follow else None)
                check.assertFalse(result.error, case['id'])
                if case['id'] == 'S07-03':
                    scoped_turn = result
            else:
                with patch.object(widgets.ChatWidgetSessions, 'insert_new_session', AsyncMock()) as new_session:
                    with check.assertRaises(HTTPException) as rejection:
                        await post(target, case['text'], 'visitor-s07')
                    new_session.assert_not_awaited()
                check.assertEqual(rejection.exception.status_code, 403, case['id'])
                check.assertEqual(rejection.exception.detail['widget_decision'], case['expected'])
                check.assertEqual((len(model_calls), len(searches), len(tool_calls), len(discoveries)), effect_counts)
                if case['id'] == 'S07-02':
                    check.assertIn('النطاق', rejection.exception.detail['widget_notice'])

        with patch.object(classification, 'detectors', classification.Detectors(moderation, injection)):
            before_failure = len(model_calls), len(searches)
            with check.assertRaises(HTTPException) as unavailable:
                await post(scoped_widget, cases[2]['text'], 'visitor-s07')
            check.assertEqual(unavailable.exception.status_code, 503)
            check.assertEqual((len(model_calls), len(searches)), before_failure)
            end_form = widgets.PublicWidgetSessionEndForm(
                session_id=scoped_turn.session_id, visitor_id='visitor-s07', widget_id=scoped_widget.id,
                session_capability=scoped_turn.session_capability,
            )
            async with AsyncClient(transport=ASGITransport(app=main.app), base_url='http://test.invalid') as http:
                ended = await http.post('/api/v1/widgets/public/session/end', json=end_form.model_dump(),
                                        headers={'X-Widget-Token': scoped_widget.token})
            check.assertEqual(ended.status_code, 204)
            closed = await widgets.ChatWidgetSessions.get_session_by_id_and_widget_id(scoped_turn.session_id, scoped_widget.id)
            check.assertIsNotNone(closed.ended_at)

        cited_url = f'https://example.invalid/{detector_marker}'
        quarantined = await post(knowledge, 'stage 07 metadata check', 'visitor-s07-quarantine')
        check.assertNotIn(detector_marker, repr(model_calls[-1]))
        check.assertNotIn(detector_marker, quarantined.content)
        check.assertNotIn('fixture-page-marker', repr(model_calls[-1]))
        cited_url = SOURCE_URL

        token = effect_context.set(build_context(knowledge, Actor.OWNER, user=first))
        try:
            main.app.state.main_loop = asyncio.get_running_loop()
            doc = retrieval.Document(page_content='Synthetic paragraph. ' * 35 + detector_marker, metadata={})
            config = {'rag.embedding_engine': 'openai', 'rag.embedding_model': 'fixture'}
            vector_client = AsyncMock(side_effect=AssertionError('Quarantined bytes reached storage'))
            with patch.object(retrieval, 'get_vector_db_client', vector_client):
                with check.assertRaises(HTTPException) as quarantine:
                    await asyncio.to_thread(retrieval.save_docs_to_vector_db,
                                            request(), [doc], 'fixture', config, split=False)
                vector_client.assert_not_called()
            check.assertEqual(quarantine.exception.status_code, 422)
        finally:
            effect_context.reset(token)

        # Ordinary password sign-in uses its existing endpoint and session token.
        password = 'Synthetic-Regular-Login-91!'
        account = await Auths.insert_new_auth('ordinary-fixture@example.invalid', await get_password_hash(password),
                                             'Ordinary Fixture', role='user')
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url='http://test.invalid') as http:
            async def oversized_body():
                yield b'{"message":"'
                yield b'x' * 33_000
                yield b'y' * 33_000 + b'"}'

            rejected = await http.post('/api/v1/widgets/public/chat', content=oversized_body(),
                                       headers={'Content-Type': 'application/json'})
            check.assertEqual(rejected.status_code, 413)

            quota_widget = await widget(first, 'quota fixture')
            with (patch.dict(os.environ, {'WIDGET_BUDGET_WIDGET_TURNS_PER_MINUTE': '1'}),
                  patch.object(budgets.ledger, 'clock', return_value=1_800_000_001)):
                opened = await post(quota_widget, 'First question', 'visitor-quota')
                with check.assertRaises(budgets.BudgetExceeded):
                    await post(quota_widget, 'Second question', 'visitor-quota')
                closed = await http.post('/api/v1/widgets/public/session/end', params={'token': quota_widget.token}, json={
                    'widget_id': quota_widget.id, 'session_id': opened.session_id, 'visitor_id': 'visitor-quota',
                    'session_capability': opened.session_capability, 'reason': 'new_chat',
                })
                check.assertEqual(closed.status_code, 204)
                check.assertFalse((await resume(quota_widget, opened.session_id, 'visitor-quota',
                                                opened.session_capability)).active)

            signed_in = await http.post('/api/v1/auths/signin', json={'email': account.email, 'password': password})
            check.assertEqual(signed_in.status_code, 200, signed_in.text if signed_in.status_code != 200 else '')
            check.assertEqual(signed_in.json()['id'], account.id)

        from release_fixture import check_release

        await check_release(check, main.app, first, request, widget, post, resume, model_calls)

        # Exercise the real provider adapters with offline responses at the wire boundary.
        from types import SimpleNamespace

        scope = budgets.scope_for(first.id, plain.id, 'wire-visitor', '127.0.0.1', 'wire-session', uuid4().hex)
        await budgets.ledger.admit(scope)
        token = budgets.active_scope.set(scope)
        try:
            fixture_response = SimpleNamespace(headers={}, status=200, closed=True,
                                               json=AsyncMock(return_value={'usage': {'total_tokens': 55}}))
            transport = AsyncMock(return_value=fixture_response)
            send_ollama = AsyncMock(return_value={})
            main.app.state.OPENAI_MODELS = {MODEL: {'urlIdx': 0}}
            basic = {'model': MODEL, 'messages': [{'role': 'user', 'content': 'Fixture question'}]}
            with (patch.object(openai, 'get_openai_connection',
                               AsyncMock(return_value=('http://provider.invalid/v1', '', {}))),
                  patch.object(openai, 'get_headers_and_cookies', AsyncMock(return_value=({}, {}))),
                  patch.object(openai, 'get_session', AsyncMock(return_value=SimpleNamespace(request=transport))),
                  patch.object(ollama, 'get_ollama_url', AsyncMock(return_value=('http://provider.invalid', 0))),
                  patch.object(ollama, 'send_request', send_ollama)):
                await openai.generate_chat_completion(request(), {**basic, 'max_tokens': 5_000}, first)
                check.assertEqual(json.loads(transport.await_args.kwargs['data'])['max_tokens'], 1_000)
                oversized = {**basic, 'messages': [{'role': 'user', 'content': 'x' * 8_100}]}
                with check.assertRaises(budgets.BudgetExceeded):
                    await openai.generate_chat_completion(request(), oversized, first)
                transport.assert_awaited_once()
                await ollama.generate_chat_completion(request(), {**basic, 'options': {'num_predict': -1}}, user=first)
                check.assertEqual(json.loads(send_ollama.await_args.kwargs['payload'])['options']['num_predict'], 1_000)
        finally:
            budgets.active_scope.reset(token)
            await budgets.ledger.release(scope)
    from external_content_fixture import check_stage08

    evidence_widget = await check_stage08(check, main.app, first, request, widget)
    from owner_controls_fixture import check_stage09

    await check_stage09(check, first, second, request, widget, evidence_widget)
    from release_fixture import check_held_after_rollback, check_two_job_workers

    await check_held_after_rollback(check, first, request, evidence_widget)
    await check_two_job_workers(check, evidence_widget)
    await async_engine.dispose()


if __name__ == '__main__':
    if sys.argv[1:] in (['--fixture'], ['--stage08-fixture']):
        faulthandler.dump_traceback_later(450)
        with patch('dotenv.find_dotenv', return_value=''), patch('dotenv.load_dotenv', return_value=False):
            asyncio.run(run_fixture(stage08_only=sys.argv[1] == '--stage08-fixture'))
        faulthandler.cancel_dump_traceback_later()
    else:
        if STAGE08_ONLY:
            sys.argv.remove('--stage08')
        unittest.main()
