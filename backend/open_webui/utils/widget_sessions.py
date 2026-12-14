"""Widget conversation expiry, revocation and connector logout."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import aiohttp
from open_webui.env import AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL
from open_webui.models.chat_widgets import (
    MCP_TOOL_ID_PREFIX,
    ChatWidgetModel,
    ChatWidgetSessions,
    ChatWidgets,
)
from open_webui.models.config import Config
from open_webui.utils.widget_security.identity import widget_connector_headers
from open_webui.utils.widget_security.http import record_effect
from open_webui.utils.widget_security.pipeline import Reason
from open_webui.utils.widget_security.policy import Operation
from open_webui.utils.widget_secrets import redact_widget_session_secrets

log = logging.getLogger(__name__)

WIDGET_SESSION_END_PATH = '/widget-sessions/end'
WIDGET_SESSION_END_TIMEOUT = 5  # seconds
# When a page is hidden the visitor may be moving to another page of the site (the chat goes on)
# or closing the tab (the chat ends). The next page has this long to resume the conversation.
PAGE_HIDE_GRACE_SECONDS = 30
SESSION_END_REASONS = {
    'new_chat',
    'page_reload',
    'page_close',
    'page_unload',
    'idle_timeout',
    'visitor_mismatch',
    'deleted',
    'widget_changed',
    'token_rotated',
}

_background_tasks: set[asyncio.Task] = set()


def normalize_end_reason(reason: Optional[str]) -> str:
    return reason if reason in SESSION_END_REASONS else 'ended'


def is_hidden_past_grace(hidden_at: Optional[int], now: Optional[int] = None) -> bool:
    return hidden_at is not None and hidden_at <= (int(time.time()) if now is None else now) - PAGE_HIDE_GRACE_SECONDS


def session_expiry_reason(widget, session, now=None) -> str | None:
    now = int(time.time()) if now is None else now
    if session.ended_at is not None:
        return session.end_reason or 'ended'
    if not widget.enabled or widget.session_epoch != session.session_epoch:
        return 'widget_changed'
    if is_hidden_past_grace(session.hidden_at, now):
        return 'page_close'
    if widget.session_idle_minutes and session.last_activity_at <= now - widget.session_idle_minutes * 60:
        return 'idle_timeout'
    return None


async def current_widget_session(context):
    """Re-read durable authorization before a protected asynchronous effect."""
    widget = await ChatWidgets.get_widget_by_id(context.widget_id)
    if not widget or widget.user_id != context.owner_id:
        return None
    session = await ChatWidgetSessions.get_session_by_id_and_widget_id(context.session_id, context.widget_id)
    if (session is None or session.visitor_id != context.actor_id or session.hidden_at is not None
            or session_expiry_reason(widget, session)
            or widget.model_id != context.model_id or widget.security_policy_revision != context.revision):
        return None
    return widget


def _run_in_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _mcp_connection(server_id: str) -> Optional[dict]:
    for connection in await Config.get('tool_server.connections', []):
        if connection.get('type', '') == 'mcp' and (connection.get('info') or {}).get('id') == server_id:
            return connection
    return None


async def notify_tool_servers_session_end(
    request,
    widget: ChatWidgetModel,
    owner,
    session_id: str,
    reason: str,
) -> None:
    """Ask each MCP server of the widget to drop the login of one widget conversation."""
    from open_webui.utils.widget_security.actions import registry
    from open_webui.utils.widget_security.connections import connector_entry

    for tool_id in widget.mcp_tool_ids or []:
        if not tool_id.startswith(MCP_TOOL_ID_PREFIX):
            continue
        server_id = tool_id[len(MCP_TOOL_ID_PREFIX) :]
        started = time.perf_counter()
        context = getattr(getattr(request, 'state', None), 'widget_security_context', None)
        try:
            connection = await _mcp_connection(server_id)
            if not connection or not connection.get('url'):
                continue

            connector_entry(None, server_id, connection['url'], registry())
            try:
                headers = widget_connector_headers(connection, server_id, session_id, logout=True)
            except ValueError:
                continue
            headers['Content-Type'] = 'application/json'
            url = connection['url'].rstrip('/') + WIDGET_SESSION_END_PATH

            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=WIDGET_SESSION_END_TIMEOUT),
                trust_env=False,
            ) as http:
                async with http.post(
                    url,
                    json={'sessionId': headers['X-OpenWebUI-Widget-Session-Id'], 'reason': reason},
                    headers=headers,
                    allow_redirects=False,
                    ssl=AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL if AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL is not False else True,
                ) as response:
                    if response.status == 200:
                        log.info('Widget MCP logout acknowledged')
                    else:
                        # Servers without per-widget logins do not implement the endpoint.
                        record_effect(context, Operation.END_SESSION, started, reason=Reason.REMOTE_LOGOUT_FAILED)
        except Exception:
            record_effect(context, Operation.END_SESSION, started, reason=Reason.REMOTE_LOGOUT_FAILED)


async def end_widget_session(
    request,
    widget: ChatWidgetModel,
    owner,
    session_id: str,
    chat_id: Optional[str],
    reason: str,
    *,
    expected_hidden_at: int | None = None,
) -> bool:
    """Mark a widget conversation ended, mask its secrets and log it out of tool servers.

    The tool-server calls run in the background so page-unload beacons return at once.
    Returns False if the conversation was already ended.
    """
    reason = normalize_end_reason(reason)
    if not await ChatWidgetSessions.end_session(session_id, reason, expected_hidden_at=expected_hidden_at):
        return False

    from open_webui.utils.mcp.widget_apps import cancel_session
    from open_webui.utils.mcp.widget_bridges import revoke_session
    from open_webui.utils.widget_stream import cancel_session_turns
    cancel_session(session_id)
    revoke_session(session_id)
    cancel_session_turns(session_id)

    async def cleanup():
        try:
            await redact_widget_session_secrets(chat_id, widget.user_id, session_id, widget.id)
        except Exception:
            log.warning('Widget session redaction failed')
        if widget.mcp_enabled:
            await notify_tool_servers_session_end(request, widget, owner, session_id, reason)

    _run_in_background(cleanup())
    return True


async def revoke_widget_sessions(request, widget, owner, reason, *, before_epoch=None):
    for session in await ChatWidgetSessions.get_live_sessions(widget.id, before_epoch=before_epoch):
        await end_widget_session(request, widget, owner, session.id, session.chat_id, reason)


async def hide_widget_session(request, widget: ChatWidgetModel, owner, session_id: str) -> None:
    """The visitor's page went away. End the chat unless a page resumes it within the grace period.

    The pending end is also enforced lazily (see is_hidden_past_grace) in case this process
    restarts before the timer fires.
    """
    hidden_at = int(time.time())
    if not await ChatWidgetSessions.set_hidden_at(session_id, hidden_at):
        return
    from open_webui.utils.mcp.widget_apps import cancel_session
    from open_webui.utils.mcp.widget_bridges import revoke_session

    # Keep the authenticated connector session during navigation, but close the old page's forms.
    cancel_session(session_id)
    revoke_session(session_id)

    async def end_if_not_resumed():
        await asyncio.sleep(PAGE_HIDE_GRACE_SECONDS + 1)
        session = await ChatWidgetSessions.get_session_by_id(session_id)
        if session and not session.ended_at and session.hidden_at == hidden_at:
            await end_widget_session(request, widget, owner, session_id, session.chat_id, 'page_close',
                                     expected_hidden_at=hidden_at)

    _run_in_background(end_if_not_resumed())
