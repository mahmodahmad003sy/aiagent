"""Public chat baseline with a throwaway SQLite database and no network services."""

import asyncio
import copy
import faulthandler
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[2]
MODEL = 'fixture-model'
BRIDGE = 'fixture_bridge'
SOURCE_URL = 'https://docs.example.invalid/fixture-guide'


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
                       OLLAMA_BASE_URL='http://fixture.invalid', ANONYMIZED_TELEMETRY='false', DO_NOT_TRACK='1')
            subprocess.run([sys.executable, '-u', __file__, '--fixture'], env=env, cwd=scratch, check=True, timeout=300)


async def run_fixture():
    def deny_network(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo'}:
            raise AssertionError('Network access outside the stage fixture')

    sys.addaudithook(deny_network)
    from fastapi import Request, Response
    from starlette.responses import StreamingResponse
    import open_webui.main as main
    from open_webui.internal.db import Base, engine, async_engine
    from open_webui.models.chat_widgets import ChatWidgetForm, ChatWidgetUpdateForm
    from open_webui.routers import widget_crawl, widgets
    from open_webui.socket import main as sockets
    from open_webui.utils import chat, middleware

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
    model_calls, searches, tool_calls, discoveries = [], [], [], []
    paused_turn = asyncio.get_running_loop().create_future()
    release_model = asyncio.Event()

    def request(path='/api/v1/widgets/public/chat'):
        return Request({'type': 'http', 'method': 'POST', 'scheme': 'http', 'server': ('test.invalid', 80),
                        'client': ('127.0.0.1', 1234), 'path': path,
                        'query_string': b'', 'headers': [], 'app': main.app})

    async def post(w, text, visitor, session=None, stream=False):
        form = widgets.PublicWidgetChatForm(message=text, visitor_id=visitor, session_id=session,
                                            widget_id=w.id, stream=stream)
        return await widgets.create_public_widget_chat_message(request(), Response(), form, w.token, db=None)

    async def resume(w, session, visitor):
        form = widgets.PublicWidgetSessionResumeForm(session_id=session, visitor_id=visitor, widget_id=w.id)
        return await widgets.resume_public_widget_session(request(), Response(), form, w.token, db=None)

    async def lookup(**kwargs):
        searches.append((kwargs['user'].id, kwargs['items']))
        check.assertEqual(kwargs['items'][0]['id'], 'fixture-collection')
        return [{'source': {'name': 'Fixture guide', 'url': SOURCE_URL},
                 'document': ['fixture-page-marker'], 'metadata': [{}]}]

    async def discover(request, ids, user, *args, **kwargs):
        discoveries.append((user.id, ids))
        check.assertEqual(ids, [BRIDGE])

        async def read_fixture():
            tool_calls.append((user.id, request.state.widget_session_id))
            return 'fixture-tool-marker'

        return {'read_fixture': {'tool_id': BRIDGE, 'callable': read_fixture, 'type': 'local',
                                 'spec': {'name': 'read_fixture', 'description': 'Read fixture',
                                          'parameters': {'type': 'object', 'properties': {}}}}}

    async def provider(request, form_data, user, **kwargs):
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
            yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta}]}) + '\n\n'
            yield 'data: [DONE]\n\n'

        return StreamingResponse(chunks(), media_type='text/event-stream')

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
        replace(middleware, 'generate_queries', AsyncMock(return_value={'choices': [
            {'message': {'content': '{"queries":["fixture question"]}'}}]}))
        replace(middleware, 'get_tools', discover)
        replace(middleware, 'connect_mcp_server', connect_mcp)
        replace(widget_crawl, 'start_job', start_crawl_job)

        plain_result = await post(plain, 'fixture-first-question', 'visitor-a')
        check.assertEqual(plain_result.content, 'Fixture answer plain')
        check.assertEqual((len(model_calls), searches, discoveries, tool_calls), (1, [], [], []))
        replay = await resume(plain, plain_result.session_id, 'visitor-a')
        check.assertEqual([m.content for m in replay.messages], ['fixture-first-question', plain_result.content])
        for w, visitor in [(plain, 'visitor-b'), (knowledge, 'visitor-a'), (app_widget, 'visitor-a')]:
            check.assertFalse((await resume(w, plain_result.session_id, visitor)).active)
        follow = await post(plain, 'fixture-follow-up', 'visitor-a', plain_result.session_id)
        check.assertEqual(follow.session_id, plain_result.session_id)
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
        replay = await resume(plain, first_event['widget']['session_id'], 'visitor-d')
        check.assertEqual([m.content for m in replay.messages], ['pause-fixture', 'Fixture answer plain'])

        check.assertEqual((plain.security_policy, plain.security_policy_revision), (None, 0))
        restriction = ChatWidgetUpdateForm(security_policy={'max_message_chars': 8, 'allowed_operations': ['accept_message', 'send_model']})
        check.assertIsNone(await widgets.ChatWidgets.update_widget_by_id_and_user_id(plain.id, second.id, restriction))
        updated = await widgets.ChatWidgets.update_widget_by_id_and_user_id(plain.id, first.id, restriction)
        check.assertEqual((updated.security_policy.max_message_chars, updated.security_policy_revision), (8, 1))
        restored = await widgets.ChatWidgets.update_widget_by_id_and_user_id(
            plain.id, first.id, ChatWidgetUpdateForm(security_policy=None),
        )
        check.assertEqual((restored.security_policy, restored.security_policy_revision), (None, 2))
    await async_engine.dispose()


if __name__ == '__main__':
    if sys.argv[1:] == ['--fixture']:
        faulthandler.dump_traceback_later(240)
        with patch('dotenv.find_dotenv', return_value=''), patch('dotenv.load_dotenv', return_value=False):
            asyncio.run(run_fixture())
        faulthandler.cancel_dump_traceback_later()
    else:
        unittest.main()
