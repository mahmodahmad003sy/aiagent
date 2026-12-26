"""Widget-specific adapter for installed Workspace MCP App Bridges.

Only parsed app data crosses to the browser, never the bridge wrapper or RPC token.
Capabilities are short-lived, session-bound, and reauthorized on every request.
"""
import json
import re
import secrets
import time

from open_webui.utils.widget_security.credentials import is_credential_tool
from open_webui.utils.widget_security.identity import PRIVATE_SIGN_IN_REQUIRED, scoped_visitor_id

_apps = {}
TTL = 300


def is_app_bridge(tool):
    if tool.id.startswith('server:'):
        return False
    meta = tool.meta.model_dump() if hasattr(tool.meta, 'model_dump') else (tool.meta or {})
    title = (meta.get('manifest') or {}).get('title', '')
    return any(re.search(r'\bmcp[\s_-]+app[\s_-]+bridge\b', str(value), re.I)
               for value in (tool.name, title))


def register_result(result, tool_id, session_id, turn, *, review=None, context=None):
    from starlette.responses import HTMLResponse
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], HTMLResponse):
        result = result[0]
    if not isinstance(result, HTMLResponse) or result.status_code != 200:
        return result
    if not turn or not getattr(turn, 'allow_apps', False):
        return 'This interactive app requires streaming. Enable streaming and try again.'
    try:
        body = result.body.decode('utf-8')
        if len(body) > 3_000_000:
            raise ValueError('App too large')
        match = re.search(r'\bvar\s+config\s*=\s*', body)
        config, _ = json.JSONDecoder().raw_decode(body[match.end():])
        html = config['appHtml']
        if not isinstance(html, str) or not html or len(html) > 2_000_000:
            raise ValueError('Invalid app')
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        return 'This MCP App Bridge returned an unsupported app format. Update the bridge and try again.'
    if review is not None:
        from open_webui.utils.widget_security.actions import approved_markup

        if not approved_markup(review, 'bridge', html):
            return 'This widget app needs a new review.'
    try:
        if context is not None:
            from open_webui.utils.widget_security.delivery import approve_app_data

            approve_app_data(context, {'toolInput': config.get('toolInput', {}), 'toolResult': config.get('toolResult', {})})
    except Exception:
        return 'The widget app could not share its data.'
    now = time.monotonic()
    for key, value in list(_apps.items()):
        if value['expires'] < now:
            _apps.pop(key, None)
    if len(_apps) >= 1024:
        return 'Too many active apps. Please try again later.'
    app_id = secrets.token_urlsafe(32)
    _apps[app_id] = dict(tool_id=tool_id, session_id=session_id, expires=now + TTL,
                         turn_id=getattr(turn, 'message_id', None), requests=set())
    from asyncio import QueueFull

    try:
        turn.queue.put_nowait({'widget_bridge_app': {'id': app_id, 'html': html,
            'toolInput': config.get('toolInput', {}), 'toolResult': config.get('toolResult', {})}})
    except QueueFull:
        _apps.pop(app_id, None)
        return 'The widget app could not be opened.'
    return 'The interactive MCP app is displayed in the widget.'


def get_app(app_id, session_id):
    app = _apps.get(app_id)
    if not app or app['session_id'] != session_id or app['expires'] < time.monotonic():
        raise ValueError('App expired')
    return app


def claim_request(app, request_id):
    requests = app['requests']
    if not request_id or request_id in requests or len(requests) >= 128:
        raise ValueError('This app request is unavailable')
    requests.add(request_id)


def revoke_session(session_id, *, turn_id=None):
    for app_id, app in list(_apps.items()):
        if app['session_id'] == session_id and (turn_id is None or app.get('turn_id') == turn_id):
            for task in app.get('tasks', ()):
                task.cancel()
            _apps.pop(app_id, None)


def bridge_session_identity(request, tool_id, session_id):
    from starlette.requests import Request

    subject = scoped_visitor_id(session_id, f'bridge:{tool_id}')
    scope = {**request.scope, 'headers': [], 'query_string': b'', 'state': {'widget_session_id': subject}}
    return Request(scope), {'id': subject, 'role': 'visitor'}, subject


def accepts_widget_session(module):
    return getattr(module, 'WIDGET_SESSION_ISOLATED', False) is True


def uses_private_credentials(method, arguments):
    if method != 'tools/call':
        return False
    name = arguments.get('name')
    fields = arguments.get('arguments', {})
    return isinstance(name, str) and is_credential_tool(name, fields if isinstance(fields, dict) else ())


def wrap_bridge(function, request, tool_id, message_id, *, schema=None):
    from functools import wraps
    from inspect import isawaitable

    @wraps(function)
    async def call(*args, **kwargs):
        from open_webui.utils.widget_stream import get_widget_turn
        from starlette.responses import HTMLResponse

        context = getattr(request.state, 'widget_security_context', None)
        review = None
        if context is not None:
            from open_webui.utils.widget_sessions import current_widget_session
            from open_webui.models.users import Users
            from open_webui.routers.widgets import _ensure_app_bridge_access
            from open_webui.utils.widget_security.actions import authorize_action, reviewed_bridge
            from open_webui.utils.widget_security.connections import connect, endpoint
            from open_webui.utils.widget_security.pipeline import Destination

            review, _ = await reviewed_bridge(tool_id)
            async def current_access():
                widget = await current_widget_session(context)
                if not widget or not widget.mcp_apps_enabled or tool_id not in widget.mcp_app_tool_ids:
                    return False
                owner = await Users.get_user_by_id(widget.user_id)
                if not owner or owner.role not in {'admin', 'user'} or (await reviewed_bridge(tool_id))[0] != review:
                    return False
                await _ensure_app_bridge_access(request, [tool_id], owner, None)
                connect(context, Destination.TOOL, approved=bool(endpoint(review.destination)))
                return True

            arguments = {key: value for key, value in kwargs.items() if not key.startswith('__')}
            await authorize_action(context, tool_id, review, function.__name__, 'model', schema, arguments,
                                   current_access=current_access, turn=get_widget_turn(message_id))

        # Some Workspace bridges emit the HTML separately and return only text.
        # Intercept only this selected bridge's emitter, never arbitrary chat HTML.
        emitter = kwargs.get('__event_emitter__')
        app_results = []
        if emitter is not None:
            async def emit(event):
                if isinstance(event, dict) and event.get('type') == 'embeds':
                    data = event.get('data') or {}
                    embeds = data.get('embeds', []) if isinstance(data, dict) else []
                    if isinstance(embeds, list):
                        for html in embeds[:8]:
                            if isinstance(html, str):
                                app_results.append(register_result(
                                    HTMLResponse(html), tool_id, request.state.widget_session_id,
                                    get_widget_turn(message_id), review=review, context=context))
                    # Do not forward wrapper HTML (or its owner RPC token) to
                    # the normal emitter, chat history, or model context.
                    return
                return await emitter(event)
            kwargs['__event_emitter__'] = emit
        result = function(*args, **kwargs)
        if isawaitable(result):
            result = await result
        if app_results:
            return '\n'.join(dict.fromkeys(app_results))
        return register_result(result, tool_id, request.state.widget_session_id,
                               get_widget_turn(message_id), review=review, context=context)

    return call


async def call_bridge_app(module, method, params, request, user, tool_id, chat_id):
    """Supply a bridge's optional chat scope only from the verified session."""
    from inspect import signature

    handler = module._handle_app_request
    context = {}
    if 'chat_id' in signature(handler).parameters:
        if not chat_id:
            raise ValueError('Missing app conversation')
        context['chat_id'] = chat_id
    return await handler(method, params, request, user, tool_id, **context)
