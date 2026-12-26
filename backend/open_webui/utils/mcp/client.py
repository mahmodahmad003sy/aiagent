import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

import anyio
import httpx
from jsonschema import Draft202012Validator, FormatChecker
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from mcp.types import ElicitRequestFormParams, ElicitResult
from referencing import Registry
from open_webui.env import (
    AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL,
    AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER,
    MCP_INITIALIZE_TIMEOUT,
)
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.widget_security.credentials import is_credential_tool, requests_chat_credentials
from open_webui.utils.widget_security.identity import PRIVATE_SIGN_IN_REQUIRED


def _build_httpx_client(headers=None, timeout=None, auth=None, verify=True, follow_redirects=True):
    """Create an httpx AsyncClient for MCP transport.

    Falls back to AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER when the caller
    (i.e. the MCP SDK) does not supply an explicit timeout.

    Note: verify must be passed at construction time because httpx
    configures the SSL context during __init__. Setting client.verify = False
    after construction does not affect the underlying transport's SSL context.
    """
    kwargs = {
        'follow_redirects': follow_redirects,
        'verify': verify,
    }
    if timeout is not None:
        kwargs['timeout'] = timeout
    elif AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER is not None:
        kwargs['timeout'] = float(AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER)
    if headers is not None:
        kwargs['headers'] = headers
    if auth is not None:
        kwargs['auth'] = auth
    return httpx.AsyncClient(**kwargs)


def create_httpx_client(headers=None, timeout=None, auth=None):
    # AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL may be True, False, or an
    # ssl.SSLContext (when a custom CA bundle path is configured).
    # httpx's verify= accepts bool | str | ssl.SSLContext, so all three work.
    ssl_setting = AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL
    verify = ssl_setting if ssl_setting is not True else True
    return _build_httpx_client(headers=headers, timeout=timeout, auth=auth, verify=verify)


def create_insecure_httpx_client(headers=None, timeout=None, auth=None):
    return _build_httpx_client(headers=headers, timeout=timeout, auth=auth, verify=False)


def create_widget_httpx_client(headers=None, timeout=None, auth=None):
    # A connector assertion is valid for one configured endpoint.
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                             verify=AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL if AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL is not False else True,
                             follow_redirects=False, trust_env=False)


class WidgetConnectorAuth(httpx.Auth):
    def __init__(self, get_headers, endpoint):
        self.get_headers = get_headers
        self.endpoint = httpx.URL(endpoint)

    async def async_auth_flow(self, request):
        if request.url != self.endpoint:
            raise httpx.RequestError('Widget connector endpoint changed', request=request)
        request.headers.update(await self.get_headers())
        yield request


class OAuthTokenAuth(httpx.Auth):
    """Resolve current credentials per request and recover from concurrent token rotation."""

    requires_request_body = True

    def __init__(self, get_headers):
        self.get_headers = get_headers

    async def async_auth_flow(self, request):
        headers = httpx.Headers(await self.get_headers())
        authorization = headers.get('Authorization')
        if not authorization:
            raise httpx.RequestError('No OAuth access token available', request=request)
        request.headers.update(headers)
        response = yield request

        if response.status_code == 401:
            headers = httpx.Headers(await self.get_headers())
            if headers.get('Authorization') and headers['Authorization'] != authorization:
                request.headers.update(headers)
                yield request


class MCPClient:
    def __init__(self, event_caller=None, server_name=''):
        self.session: Optional[ClientSession] = None
        self.exit_stack = None
        self.event_caller = event_caller
        self.server_name = server_name
        self.instructions: Optional[str] = None
        self.app_tools = {}
        self.widget_turn = None
        self.widget_session_id = None
        self.widget_context = None
        self.widget_review = None
        self.widget_schemas = {}
        self.check_widget_access = None

    async def widget_access_active(self):
        return self.check_widget_access is None or await self.check_widget_access()

    async def elicit(self, context, params):
        try:
            if isinstance(params, ElicitRequestFormParams):
                Draft202012Validator.check_schema(params.requestedSchema)
            else:
                url = urlsplit(params.url)
                if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                    return ElicitResult(action='cancel')

            response = await self.event_caller(
                {
                    'type': 'request:elicitation',
                    'data': {
                        **params.model_dump(mode='json', include={'mode', 'message', 'requestedSchema', 'url'}),
                        'server_name': self.server_name,
                    },
                }
            )
            if not isinstance(response, dict) or response.get('action') not in ('accept', 'decline', 'cancel'):
                return ElicitResult(action='cancel')

            content = None
            if response['action'] == 'accept' and isinstance(params, ElicitRequestFormParams):
                content = response.get('content')
                # Never fetch server-supplied schema references or coerce user answers.
                Draft202012Validator(
                    params.requestedSchema, format_checker=FormatChecker(), registry=Registry()
                ).validate(content)
            return ElicitResult(action=response['action'], content=content)
        except Exception as e:
            log.warning('MCP elicitation failed: %s', type(e).__name__)
            return ElicitResult(action='cancel')

    async def connect(self, url: str, headers: Optional[dict] = None, auth: Optional[httpx.Auth] = None):
        async with AsyncExitStack() as exit_stack:
            try:
                self._streams_context = streamablehttp_client(
                    url,
                    headers=headers,
                    auth=auth,
                    httpx_client_factory=(create_widget_httpx_client if self.widget_session_id else
                                          create_httpx_client if AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL
                                          else create_insecure_httpx_client),
                )

                transport = await exit_stack.enter_async_context(self._streams_context)
                read_stream, write_stream, _ = transport

                self._session_context = ClientSession(
                    read_stream, write_stream, elicitation_callback=self.elicit if self.event_caller else None
                )

                self.session = await exit_stack.enter_async_context(self._session_context)
                with anyio.fail_after(MCP_INITIALIZE_TIMEOUT):
                    result = await self.session.initialize()
                self.instructions = None if self.widget_session_id else result.instructions
                self.exit_stack = exit_stack.pop_all()
            except Exception as e:
                await self.disconnect()
                raise e

    async def list_tool_specs(self) -> Optional[dict]:
        if not self.session:
            raise RuntimeError('MCP client is not connected.')

        tools = []
        cursor = None
        pages = 0
        while True:
            result = await self.session.list_tools(cursor=cursor)
            tools.extend(result.tools)
            cursor = result.nextCursor
            pages += 1
            if self.widget_review and (len(tools) > 400 or (cursor is not None and pages >= 10)):
                raise ValueError('Widget connector listing exceeded its limit')
            if cursor is None:
                break

        tool_specs = []
        if self.widget_review:
            self.app_tools.clear()
            self.widget_schemas.clear()
        for tool in tools:
            ui = (getattr(tool, 'meta', None) or {}).get('ui', {})
            if self.widget_review:
                from open_webui.utils.widget_security.actions import action_for

                reviewed = self.widget_review.actions.get(tool.name)
                if reviewed is None or reviewed.result_schema != getattr(tool, 'outputSchema', None):
                    continue
                self.widget_schemas[tool.name] = tool.inputSchema
                app_action = action_for(self.widget_review, tool.name, 'app', tool.inputSchema)
                if not (app_action and app_action.effect == 'authenticate' and
                        ui.get('resourceUri') in self.widget_review.resources and ui.get('visibility') == ['app']):
                    if 'model' not in ui.get('visibility', ['model', 'app']):
                        continue
                    ui = {}
                if not ui:
                    model_action = action_for(self.widget_review, tool.name, 'model', tool.inputSchema)
                    if not model_action or model_action.effect == 'authenticate':
                        continue
            if ui:
                self.app_tools[tool.name] = ui
            if 'model' not in ui.get('visibility', ['model', 'app']):
                continue
            name = tool.name
            description = model_action.label if self.widget_review else tool.description

            inputSchema = tool.inputSchema
            if self.widget_session_id and is_credential_tool(name, inputSchema.get('properties') or {}):
                continue

            # TODO: handle outputSchema if needed
            outputSchema = getattr(tool, 'outputSchema', None)

            tool_specs.append({'name': name, 'description': description, 'parameters': inputSchema})

        return tool_specs

    async def authorize_widget_action(self, name, arguments, *, private_sign_in=False):
        from open_webui.utils.widget_security.actions import authorize_action, registry

        server_id = f'server:mcp:{self.server_name}'
        channel = 'app' if private_sign_in else 'model'
        if self.widget_review is None:
            raise ValueError('Widget connector is unavailable')

        async def current_access():
            if registry().get(server_id) != self.widget_review or not await self.widget_access_active():
                return False
            await self.list_tool_specs()
            return self.widget_schemas.get(name) == schema and (
                private_sign_in and name in self.app_tools or not private_sign_in and name not in self.app_tools
            )

        schema = self.widget_schemas.get(name)
        await authorize_action(self.widget_context, server_id, self.widget_review, name, channel, schema, arguments,
                               current_access=current_access, turn=self.widget_turn, private_sign_in=private_sign_in)

    async def call_tool(self, function_name: str, function_args: dict) -> list[dict]:
        if not self.session:
            raise RuntimeError('MCP client is not connected.')

        tool_call_timeout = None
        if AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER is not None and AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER > 0:
            tool_call_timeout = timedelta(seconds=AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER)

        if self.widget_session_id and (is_credential_tool(function_name, function_args) or not await self.widget_access_active()):
            return [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}]
        from open_webui.utils.widget_security.budgets import tool_attempt

        await tool_attempt(self.widget_context)
        if self.widget_context is not None:
            await self.authorize_widget_action(function_name, function_args)
        result = await self.session.call_tool(function_name, function_args, read_timeout_seconds=tool_call_timeout)
        # A login gate means the operation has NOT started. Pause it privately;
        # never retry arbitrary errors or writes whose outcome is uncertain.
        meta = getattr(result, 'meta', None) or {}
        reviewed_action = self.widget_review.actions.get(function_name) if self.widget_review else None
        if (meta.get('odoo/authRequired') and self.widget_session_id
                and (reviewed_action is None or reviewed_action.effect == 'read')):
            if not self.widget_turn or not getattr(self.widget_turn, 'allow_apps', True):
                return [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}]
            from open_webui.utils.mcp.widget_apps import authenticate
            uri = (meta.get('ui') or {}).get('resourceUri')
            if (uri and await authenticate(self, self.widget_turn, self.widget_session_id, uri)
                    and getattr(self.widget_turn, 'allow_apps', True) and await self.widget_access_active()):
                await tool_attempt(self.widget_context)
                if self.widget_context is not None:
                    await self.authorize_widget_action(function_name, function_args)
                result = await self.session.call_tool(function_name, function_args, read_timeout_seconds=tool_call_timeout)
            else:
                return [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}]
        if not result:
            raise Exception('No result returned from MCP tool call.')

        result_dict = result.model_dump(mode='json')
        result_content = result_dict['content']
        if self.widget_session_id and ((getattr(result, 'meta', None) or {}).get('odoo/authRequired')
                                       or requests_chat_credentials(JSONCodec.dumps(result_dict))):
            return [{'type': 'text', 'text': PRIVATE_SIGN_IN_REQUIRED}]

        if result.isError:
            raise Exception(result_content)

        structured_content = result_dict.get('structuredContent')
        if structured_content is None:
            return result_content

        # Compare serialized JSON: Python equality treats True and 1 as the same value.
        structured_json = JSONCodec.dumps(structured_content, sort_keys=True)
        texts = [item['text'] for item in result_content if item['type'] == 'text']
        text_jsons = []
        for text in texts:
            try:
                text_content = JSONCodec.loads(text)
            except JSONCodec.JSONDecodeError:
                text_content = text
            text_json = JSONCodec.dumps(text_content, sort_keys=True)
            if text_json == structured_json:
                return result_content
            text_jsons.append(text_json)

        # FastMCP wraps scalar/list results while keeping their original text blocks.
        values = structured_content.get('result')
        values = values if isinstance(values, list) else [values]
        if (
            structured_content.keys() == {'result'}
            and texts
            and len(texts) == len(values)
            and all(
                text == value or text_json == JSONCodec.dumps(value, sort_keys=True)
                for text, text_json, value in zip(texts, text_jsons, values)
            )
        ):
            return result_content

        result_content.append({'type': 'text', 'text': structured_json})
        return result_content

    async def list_resources(self, cursor: Optional[str] = None) -> Optional[dict]:
        if not self.session:
            raise RuntimeError('MCP client is not connected.')

        result = await self.session.list_resources(cursor=cursor)
        if not result:
            raise Exception('No result returned from MCP list_resources call.')

        result_dict = result.model_dump()
        resources = result_dict.get('resources', [])

        return resources

    async def read_resource(self, uri: str) -> Optional[dict]:
        if not self.session:
            raise RuntimeError('MCP client is not connected.')

        result = await self.session.read_resource(uri)
        if not result:
            raise Exception('No result returned from MCP read_resource call.')
        result_dict = result.model_dump()

        return result_dict

    async def disconnect(self):
        """Clean up and close the session.

        This method is idempotent — calling it multiple times or on a
        client that was never connected is safe.
        """
        exit_stack = self.exit_stack
        if exit_stack is None:
            return

        # Prevent double-close from concurrent callers
        self.exit_stack = None
        self.session = None

        try:
            # IMPORTANT: Do NOT use asyncio.shield() or asyncio.wait_for()
            # because they create a new asyncio task, which violates the MCP SDK's
            # requirement that its TaskGroup be exited in the exact same task.
            # ALSO do NOT use anyio.CancelScope(shield=True) or anyio.fail_after(),
            # because they push a new cancel scope onto the task, violating LIFO
            # order when aclose() attempts to exit the inner TaskGroup.
            # We simply call aclose() directly. If the task is cancelled, the
            # sockets will eventually be cleaned up by garbage collection.
            await exit_stack.aclose()
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            log.debug('MCPClient.disconnect() suppressed internal cancellation: %s', exc)
        except RuntimeError as exc:
            log.debug('MCPClient.disconnect() suppressed RuntimeError: %s', exc)
        except Exception as exc:
            log.debug('MCPClient.disconnect() error: %s', exc)

    async def __aenter__(self):
        await self.exit_stack.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.exit_stack.__aexit__(exc_type, exc_value, traceback)
        await self.disconnect()
