"""Ephemeral private MCP App interaction while a widget tool call is paused.

Credentials flow only through this queue to the existing MCP session. They never
become chat messages, model inputs, saved events, or log entries. In-process like
the existing widget stream; deployments must route a conversation to one worker.
"""
import asyncio
import secrets
from dataclasses import dataclass, field

APP_TIMEOUT = 300
_apps = {}


@dataclass
class PendingApp:
    session_id: str
    allowed_tools: set
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=2))
    closed: bool = False
    requests: set[str] = field(default_factory=set)
    running: asyncio.Future | None = None
    turn_id: str | None = None


async def submit(app_id, session_id, name, arguments, *, context=None, request_id=None):
    pending = _apps.get(app_id)
    if not pending or pending.closed or pending.session_id != session_id:
        raise ValueError('This sign-in form has closed. Please try your request again.')
    if (name not in pending.allowed_tools and name != '__cancel__') or not isinstance(arguments, dict):
        raise ValueError('This action is not available in the sign-in form.')
    if context is not None:
        from open_webui.utils.widget_security.http import authorize
        from open_webui.utils.widget_security.pipeline import Destination
        from open_webui.utils.widget_security.policy import Operation

        if name == '__cancel__':
            authorize(context, Operation.END_SESSION, pending.session_id, Destination.WIDGET)
        else:
            authorize(context, Operation.EXECUTE, name, Destination.TOOL)
            if not request_id or request_id in pending.requests or len(pending.requests) >= 32:
                raise ValueError('This sign-in attempt is unavailable')
    if name == '__cancel__':
        # Mark closed immediately, including while the upstream login is in
        # flight. A successful late login must not resume a cancelled action.
        cancel_session(session_id)
        return {'cancelled': True}
    future = asyncio.get_running_loop().create_future()
    try:
        pending.queue.put_nowait((name, arguments, future))
    except asyncio.QueueFull:
        raise ValueError('Please wait for the current sign-in attempt.') from None
    if request_id:
        pending.requests.add(request_id)
    try:
        return await asyncio.wait_for(future, timeout=60)
    except (TimeoutError, asyncio.CancelledError):
        cancel_session(session_id)
        raise


async def authenticate(client, turn, session_id, resource_uri):
    """Serve app calls on the original MCP task, then resume only after success."""
    if not isinstance(resource_uri, str) or not resource_uri.startswith('ui://'):
        return False
    allowed = {name for name, meta in client.app_tools.items()
               if meta.get('resourceUri') == resource_uri and meta.get('visibility') == ['app']}
    if not allowed or not await client.widget_access_active():
        return False
    if client.widget_context is not None:
        from open_webui.utils.widget_security.http import authorize
        from open_webui.utils.widget_security.pipeline import Destination
        from open_webui.utils.widget_security.policy import Operation

        from open_webui.utils.widget_security.pipeline import Attributes

        review = getattr(client, 'widget_review', None)
        authorize(client.widget_context, Operation.READ_RESOURCE, resource_uri, Destination.TOOL,
                  Attributes(action_approved=bool(review and resource_uri in review.resources)))
    resource = await client.read_resource(resource_uri)
    html = next((item.get('text') for item in resource.get('contents', [])
                 if item.get('mimeType') == 'text/html;profile=mcp-app'), None)
    if client.widget_context is not None:
        from open_webui.utils.widget_security.actions import approved_markup

        if not approved_markup(review, resource_uri, html):
            return False
    if (not html or len(html) > 2_000_000 or not getattr(turn, 'allow_apps', True)
            or not await client.widget_access_active()):
        return False
    app_id = secrets.token_urlsafe(32)
    pending = PendingApp(session_id, allowed, turn_id=getattr(turn, 'message_id', None))
    _apps[app_id] = pending
    try:
        turn.queue.put_nowait({'widget_app': {'id': app_id, 'html': html}})
        async with asyncio.timeout(APP_TIMEOUT):
            while True:
                try:
                    name, arguments, future = await asyncio.wait_for(pending.queue.get(), timeout=2)
                except TimeoutError:
                    if not await client.widget_access_active():
                        return False
                    continue
                if future.cancelled():
                    arguments.clear()
                    continue
                if name is None:  # Conversation ended or user cancelled.
                    if not future.done():
                        future.set_result({'cancelled': True})
                    return False
                try:
                    if pending.closed or not getattr(turn, 'allow_apps', True) or not await client.widget_access_active():
                        if not future.done():
                            future.set_result({'content': [], 'isError': True})
                        return False
                    if pending.closed or future.cancelled():
                        return False
                    from open_webui.utils.widget_security.budgets import BudgetExceeded, LIMIT_MESSAGE, tool_attempt

                    pending.running = future
                    try:
                        await tool_attempt(client.widget_context)
                    except BudgetExceeded:
                        if not future.done():
                            future.set_result({'content': [{'type': 'text', 'text': LIMIT_MESSAGE}], 'isError': True})
                        return False
                    if pending.closed or future.cancelled() or not await client.widget_access_active():
                        return False
                    if client.widget_context is not None:
                        await client.authorize_widget_action(name, arguments, private_sign_in=True)
                        if pending.closed or future.cancelled():
                            return False
                    response = await client.session.call_tool(name, arguments)
                    data = response.model_dump(mode='json')
                    authenticated = not data.get('isError') and (data.get('structuredContent') or {}).get('authenticated') is True
                    if authenticated and client.widget_context is not None:
                        from open_webui.utils.widget_security.actions import remember_sign_in

                        remember_sign_in(client.widget_context, f'server:mcp:{client.server_name}',
                                         client.widget_review.destination,
                                         data['structuredContent'].get('widget_action_grants'))
                    data = {'content': [{'type': 'text', 'text': 'Signed in.' if authenticated else 'Sign-in failed.'}],
                            'structuredContent': {'authenticated': authenticated}, 'isError': not authenticated}
                except Exception:
                    data = {'content': [{'type': 'text', 'text': 'Could not connect. Please try again.'}], 'isError': True}
                finally:
                    pending.running = None
                    arguments.clear()
                if pending.closed or future.cancelled():
                    return False
                future.set_result(data)
                if not data.get('isError') and (data.get('structuredContent') or {}).get('authenticated') is True:
                    return True
    except (TimeoutError, asyncio.QueueFull):
        return False
    finally:
        pending.closed = True
        _apps.pop(app_id, None)
        while not pending.queue.empty():
            _, arguments, future = pending.queue.get_nowait()
            arguments.clear()
            if not future.done():
                future.set_result({'content': [{'type': 'text', 'text': 'Sign-in form closed.'}], 'isError': True})
        try:
            turn.queue.put_nowait({'widget_app_closed': {'id': app_id}})
        except asyncio.QueueFull:
            pass


def cancel_session(session_id, *, turn_id=None):
    for pending in list(_apps.values()):
        if pending.session_id == session_id and (turn_id is None or pending.turn_id == turn_id):
            pending.closed = True
            if pending.running and not pending.running.done():
                pending.running.set_result({'content': [], 'isError': True})
            while not pending.queue.empty():
                _, arguments, future = pending.queue.get_nowait()
                arguments.clear()
                if not future.done():
                    future.cancel()
            pending.queue.put_nowait((None, {}, asyncio.get_running_loop().create_future()))
