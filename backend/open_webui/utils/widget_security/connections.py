"""Lookup and connection checks at widget network boundaries."""

import asyncio
import os
import socket
from contextvars import ContextVar
from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import HTTPException

from open_webui.utils.widget_security.context import Actor
from open_webui.utils.widget_security.http import authorize
from open_webui.utils.widget_security.identity import canonical_origin
from open_webui.utils.widget_security.pipeline import Attributes, Destination
from open_webui.utils.widget_security.policy import Operation

effect_context = ContextVar('widget_effect_context', default=None)


def endpoint(value, *, schemes=('https',)):
    if not isinstance(value, str) or not canonical_origin(value, allow_path=True):
        return None
    parts = urlsplit(value)
    if parts.scheme not in schemes or parts.query or parts.fragment:
        return None
    return value


def connect(context, destination, *, approved=True):
    if context is not None:
        authorize(context, Operation.CONNECT, destination.value, destination,
                  Attributes(destination_approved=approved))


def provider_connect():
    connect(effect_context.get(), Destination.PROVIDER)


def assert_public_addresses(addresses):
    from open_webui.retrieval.web.utils import _embedded_ipv4

    parsed = [ip_address(address) for address in addresses]
    candidates = parsed + [value for address in parsed for value in _embedded_ipv4(address)]
    if not candidates or any(not item.is_global or item.is_multicast for item in candidates):
        raise ValueError('Widget website destination must be public')


async def public_connect(url, validator):
    context = effect_context.get()
    if context is not None:
        if context.actor is Actor.JOB:
            from open_webui.models.chat_widgets import ChatWidgets

            widget = await ChatWidgets.get_widget_by_id(context.widget_id)
            if (not widget or widget.user_id != context.owner_id
                    or widget.security_policy_revision != context.revision):
                connect(context, Destination.WEBSITE, approved=False)
        allowed = os.getenv('WIDGET_CRAWL_ALLOWED_ORIGINS')
        origin = canonical_origin(url, allow_path=True)
        origins = {canonical_origin(item.strip()) for item in allowed.split(',')} if allowed is not None else None
        connect(context, Destination.WEBSITE, approved=bool(origin and (origins is None or origin in origins)))
        from open_webui.retrieval.web.utils import resolve_hostname

        # This IP rule applies even when the ordinary web-fetch configuration allows LAN access.
        try:
            ipv4, ipv6 = await asyncio.to_thread(resolve_hostname, urlsplit(url).hostname)
        except (socket.gaierror, UnicodeError) as exc:
            raise ValueError('Widget website destination could not be resolved') from exc
        assert_public_addresses([*ipv4, *ipv6])
    await asyncio.to_thread(validator, url)


def connector_entry(context, server_id, url, registry):
    entry = registry.get(f'server:mcp:{server_id}')
    approved_url = endpoint(url)
    # Keep the existing, explicitly enabled loopback Odoo deployment compatible.
    if (url == os.getenv('ODOO_MCP_URL') and os.getenv('ODOO_MCP_WIDGET_ASSERTIONS') == 'true'
            and endpoint(url, schemes=('http',)) and urlsplit(url).hostname in {'localhost', '127.0.0.1', '::1'}):
        approved_url = url
    approved = bool(entry and approved_url and entry.destination == url)
    connect(context, Destination.TOOL, approved=approved)
    if not approved:
        raise HTTPException(403, 'Widget connector is unavailable')
    return entry
