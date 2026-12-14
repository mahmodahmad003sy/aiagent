"""Stage 03 identity and credential boundaries with synthetic connectors."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt

from test_apps_baseline import FixtureToolServer, definitions
from open_webui.utils.widget_security.credentials import contains_likely_secret, requests_chat_credentials, safe_widget_text
from open_webui.utils.widget_security.identity import (
    PRIVATE_SIGN_IN_REQUIRED, canonical_origin, issue_session_capability, valid_session_capability, widget_connector_headers,
)


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        signer = patch('open_webui.utils.widget_security.identity._key', side_effect=lambda purpose: (purpose * 4)[:32])
        signer.start()
        self.addCleanup(signer.stop)
        self.widget = SimpleNamespace(id='widget', session_epoch=3)
        self.session = SimpleNamespace(id='visitor-session-a', visitor_id='visitor-a', session_epoch=3)

    def test_s03_02_capability_checks_widget_tab_origin_expiry_and_epoch(self):
        origin = 'https://fixture.invalid:8443'
        capability = issue_session_capability(self.widget, self.session, origin)
        self.assertTrue(valid_session_capability(capability, self.widget, self.session, origin))
        self.assertFalse(valid_session_capability(None, self.widget, self.session, origin))
        self.assertFalse(valid_session_capability(capability, self.widget, self.session, 'https://fixture.invalid'))
        visitor_b = SimpleNamespace(id='visitor-session-b', visitor_id='visitor-b', session_epoch=3)
        self.assertFalse(valid_session_capability(capability, self.widget, visitor_b, origin))
        with patch('open_webui.utils.widget_security.identity.time.time', return_value=0):
            expired = issue_session_capability(self.widget, self.session, origin)
        self.assertFalse(valid_session_capability(expired, self.widget, self.session, origin))
        self.widget.session_epoch += 1
        self.assertFalse(valid_session_capability(capability, self.widget, self.session, origin))
        self.assertEqual(canonical_origin('https://FIXTURE.invalid:443'), 'https://fixture.invalid')
        self.assertIsNone(canonical_origin('null'))

    def test_s03_02_connector_uses_opaque_per_service_identity_and_signed_logout(self):
        secret = 'fixture-connector-signing-key-only-32-bytes'
        connection = {'url': 'https://fixture.invalid/mcp', 'key': secret, 'auth_type': 'session',
                      'headers': {'Authorization': 'fixture-owner-key'}, 'config': {'widget_isolated': True}}
        one = widget_connector_headers(connection, 'fixture', self.session.id)
        other = widget_connector_headers(connection, 'fixture', 'visitor-session-b')
        logout = widget_connector_headers(connection, 'fixture', self.session.id, logout=True)
        self.assertNotEqual(one['X-OpenWebUI-Widget-Session-Id'], other['X-OpenWebUI-Widget-Session-Id'])
        self.assertNotEqual(one['X-OpenWebUI-Widget-Session-Id'], widget_connector_headers(connection, 'other', self.session.id)['X-OpenWebUI-Widget-Session-Id'])
        audience = 'fixture:https://fixture.invalid/mcp'
        claims = jwt.decode(logout['X-OpenWebUI-Widget-Assertion'], secret, algorithms=['HS256'], audience=audience)
        self.assertEqual((claims['sub'], claims['purpose']), (one['X-OpenWebUI-Widget-Session-Id'], 'logout'))
        self.assertNotIn('Authorization', one)
        self.assertNotIn('fixture-owner-key', json.dumps(one))
        self.assertNotIn(secret, json.dumps(one))
        with patch.dict(os.environ, {'ODOO_MCP_WIDGET_ASSERTIONS': 'false'}), self.assertRaises(ValueError):
            widget_connector_headers({**connection, 'config': {}}, 'fixture', self.session.id)

    async def test_s03_05_legacy_password_tool_and_chat_prompt_are_unavailable(self):
        client_class = definitions('utils/mcp/client.py', {'MCPClient'}, AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER=None,
                                   JSONCodec=json)['MCPClient']
        client = client_class()
        server = FixtureToolServer()
        client.session, client.widget_session_id = server, self.session.id
        self.assertEqual(await client.call_tool('odoo_login', {'password': 'fixture-value'}),
                         [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}])
        self.assertEqual(server.calls, [])
        client.session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(meta={}, isError=True,
            model_dump=lambda **kwargs: {'content': [{'type': 'text', 'text': 'Please enter your password in chat.'}]})))
        self.assertEqual(await client.call_tool('read_fixture', {}), [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}])
        self.assertTrue(contains_likely_secret('OTP: fixture-123456'))
        self.assertFalse(contains_likely_secret('How do I reset my password?'))
        self.assertFalse(requests_chat_credentials('Do not share your password.'))
        self.assertEqual(safe_widget_text('Please type your verification code.'), PRIVATE_SIGN_IN_REQUIRED)
