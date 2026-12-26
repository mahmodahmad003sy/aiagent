"""Capabilities for widget conversations and signed, connector-specific identities."""

from __future__ import annotations

import hmac
from ipaddress import ip_address
import os
import time
from urllib.parse import urlsplit

import jwt

SESSION_CAPABILITY_SECONDS = 30 * 60
CONNECTOR_ASSERTION_SECONDS = 60
PRIVATE_SIGN_IN_REQUIRED = 'This action requires a private sign-in. Use the sign-in form if available, or contact the site for help.'


def canonical_origin(value: str | None, *, allow_path: bool = False) -> str | None:
    if not value or any(char.isspace() or char == '\\' for char in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
                or url.password is not None or (not allow_path and (url.path not in {'', '/'} or url.query or url.fragment))):
            return None
        host = url.hostname.lower()
        port = url.port
    except ValueError:
        return None
    if ':' in host:
        host = f'[{host}]'
    default_port = 443 if url.scheme == 'https' else 80
    return f'{url.scheme}://{host}' + (f':{port}' if port is not None and port != default_port else '')


def request_origin(request) -> str | None:
    origin = request.headers.get('origin')
    if origin is not None:
        return canonical_origin(origin)
    referer = request.headers.get('referer')
    if referer is not None:
        return canonical_origin(referer, allow_path=True)
    if request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}:
        return None
    return canonical_origin(str(request.base_url), allow_path=True)


def _key(purpose: bytes) -> bytes:
    from open_webui.env import WEBUI_SECRET_KEY

    if not WEBUI_SECRET_KEY:
        raise ValueError('Widget security requires a configured signing key')
    return hmac.digest(WEBUI_SECRET_KEY.encode(), purpose, 'sha256')


def _session_claims(widget, session, origin: str) -> dict:
    return {'widget': widget.id, 'sub': session.id, 'visitor': session.visitor_id,
            'epoch': widget.session_epoch, 'origin': origin}


def issue_session_capability(widget, session, origin: str) -> str:
    claims = _session_claims(widget, session, origin)
    claims['exp'] = int(time.time()) + SESSION_CAPABILITY_SECONDS
    return jwt.encode(claims, _key(b'widget-browser-session'), algorithm='HS256')


def valid_session_capability(capability: str | None, widget, session, origin: str | None) -> bool:
    if not capability or not origin or session.session_epoch != widget.session_epoch:
        return False
    try:
        claims = jwt.decode(capability, _key(b'widget-browser-session'), algorithms=['HS256'],
                            options={'require': ['exp']})
    except (jwt.InvalidTokenError, ValueError):
        return False
    return all(claims.get(key) == value for key, value in _session_claims(widget, session, origin).items())


def scoped_visitor_id(session_id: str, audience: str) -> str:
    return hmac.digest(_key(b'widget-connector-identity'), f'{audience}\0{session_id}'.encode(), 'sha256').hex()


def widget_connector_headers(connection: dict, server_id: str, session_id: str, *, logout: bool = False) -> dict:
    """Issue an assertion for an explicitly configured visitor-isolated connector."""
    url = connection.get('url', '').rstrip('/')
    origin = canonical_origin(url, allow_path=True)
    if not origin or urlsplit(url).query or urlsplit(url).fragment:
        raise ValueError(PRIVATE_SIGN_IN_REQUIRED)
    if origin.startswith('http://'):
        host = urlsplit(origin).hostname
        try:
            loopback = ip_address(host).is_loopback
        except ValueError:
            loopback = host == 'localhost'
        if not loopback:
            raise ValueError(PRIVATE_SIGN_IN_REQUIRED)
    odoo_url = os.getenv('ODOO_MCP_URL', '').rstrip('/')
    if url and url == odoo_url and os.getenv('ODOO_MCP_WIDGET_ASSERTIONS') == 'true':
        secret = os.getenv('ODOO_MCP_HOST_SECRET', '')
    elif (connection.get('config') or {}).get('widget_isolated') is True:
        secret = connection.get('key', '')
    else:
        secret = ''
    if not url or not server_id or not secret:
        raise ValueError(PRIVATE_SIGN_IN_REQUIRED)
    audience = f'{server_id}:{url}'
    subject = scoped_visitor_id(session_id, audience)
    now = int(time.time())
    assertion = jwt.encode(
        {'sub': subject, 'aud': audience, 'iat': now, 'exp': now + CONNECTOR_ASSERTION_SECONDS,
         'purpose': 'logout' if logout else 'connect'},
        secret, algorithm='HS256',
    )
    return {'X-OpenWebUI-Widget-Session-Id': subject, 'X-OpenWebUI-Widget-Assertion': assertion}
