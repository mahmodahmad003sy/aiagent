"""Operator-reviewed widget actions and single-use host confirmations."""

import asyncio
import hashlib
import json
import os
import time
from functools import lru_cache
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from open_webui.utils.widget_security.http import authorize, decide
from open_webui.utils.widget_security.pipeline import Attributes, Destination
from open_webui.utils.widget_security.policy import Operation, Outcome, PLATFORM_REVISION

APPROVAL_SECONDS = 90
_sign_ins = {}


class ReviewedAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    effect: Literal['read', 'write', 'authenticate']
    visibility: set[Literal['model', 'app']]
    arguments_schema: dict
    result_schema: dict | None = None
    label: str = Field(min_length=1, max_length=120)
    target_field: str | None = None
    targets: list[str | int] = Field(default_factory=list)
    requires_grant: bool = False


class ReviewedServer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    destination: str
    actions: dict[str, ReviewedAction]
    bridge_sha256: str | None = None
    bridge_valves_sha256: str | None = None
    authenticated_via: str | None = None
    resources: set[str] = Field(default_factory=set)
    app_markup: dict[str, str] = Field(default_factory=dict)


@lru_cache(maxsize=2)
def _registry(raw):
    try:
        return {key: ReviewedServer.model_validate(value) for key, value in json.loads(raw).items()}
    except (AttributeError, ValueError, ValidationError):
        return {}


def registry():
    return _registry(os.getenv('WIDGET_ACTION_REGISTRY', '{}'))


def action_selection_key(server_id, name):
    return hashlib.sha256(_json([server_id, name]).encode()).hexdigest()


def register_bridge(tool):
    entry = registry().get(tool.id)
    if entry and entry.bridge_sha256 and isinstance(tool.content, str):
        if hashlib.sha256(tool.content.encode()).hexdigest() == entry.bridge_sha256:
            return entry
    raise HTTPException(403, 'Widget bridge has not been reviewed')


async def reviewed_bridge(tool_id):
    from open_webui.models.tools import Tools

    tool = await Tools.get_tool_by_id(tool_id)
    if tool is None:
        raise HTTPException(403, 'Widget bridge is unavailable')
    review = register_bridge(tool)
    valves = await Tools.get_tool_valves_by_id(tool_id) or {}
    if hashlib.sha256(_json(valves).encode()).hexdigest() != review.bridge_valves_sha256:
        raise HTTPException(403, 'Widget bridge configuration has changed')
    return review, valves


async def load_reviewed_bridge(tool_id, review):
    from open_webui.models.tools import Tools
    from open_webui.utils.plugin import load_tool_module_by_id

    tool = await Tools.get_tool_by_id(tool_id)
    if tool is None or register_bridge(tool) != review:
        raise HTTPException(403, 'Widget bridge review changed')
    module, _, _ = await load_tool_module_by_id(tool_id, content=tool.content, install_requirements=False)
    return module


def action_for(server, name, channel, schema):
    action = server.actions.get(name)
    return action if action and channel in action.visibility and action.arguments_schema == schema else None


def approved_markup(server, resource, html):
    return bool(server and isinstance(html, str) and
                hashlib.sha256(html.encode()).hexdigest() == server.app_markup.get(resource))


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _safe_schema(schema):
    if isinstance(schema, dict):
        return not any(key in schema for key in ('$ref', '$dynamicRef', '$recursiveRef')) and all(
            _safe_schema(value) for value in schema.values()
        )
    if isinstance(schema, list):
        return all(_safe_schema(value) for value in schema)
    return True


def _valid_arguments(action, arguments):
    schema = action.arguments_schema
    properties = schema.get('properties') or {}
    if (schema.get('type') != 'object' or not isinstance(properties, dict)
            or not isinstance(arguments, dict) or set(arguments) - properties.keys()):
        return False
    try:
        if len(_json(arguments).encode()) > 16_384 or not _safe_schema(schema):
            return False
        Draft202012Validator.check_schema(schema)
        if not Draft202012Validator(schema).is_valid(arguments):
            return False
    except (ValueError, SchemaError, RecursionError):
        return False
    if action.target_field:
        value = arguments.get(action.target_field)
        return any(type(value) is type(target) and value == target for target in action.targets)
    return action.effect != 'write'


def _sign_in_key(context, server_id, destination):
    return context.owner_id, context.widget_id, context.session_id, context.revision, server_id, destination


def has_target_grant(context, server_id, server, name, target):
    authority = server.authenticated_via or server_id
    expiry, grants = _sign_ins.get(_sign_in_key(context, authority, server.destination), (0, {}))
    return expiry > time.monotonic() and any(
        type(target) is type(value) and target == value for value in grants.get(name, ())
    )


def remember_sign_in(context, server_id, destination, grants):
    now = time.monotonic()
    for key, (expiry, _) in list(_sign_ins.items()):
        if expiry <= now:
            _sign_ins.pop(key, None)
    if len(_sign_ins) < 4096:
        validated = {
            name: tuple(value for value in targets[:100] if type(value) is int or
                        isinstance(value, str) and len(value) <= 128)
            for name, targets in list(grants.items())[:100]
            if isinstance(name, str) and len(name) <= 128 and isinstance(targets, list)
        } if isinstance(grants, dict) else {}
        _sign_ins[_sign_in_key(context, server_id, destination)] = now + 300, validated


def _binding(context, server_id, server, name, arguments, channel, action):
    return hashlib.sha256(_json([
        context.actor_id, context.owner_id, context.widget_id, context.session_id, context.turn_id,
        PLATFORM_REVISION, context.revision, server_id, server.destination, server.bridge_sha256,
        server.bridge_valves_sha256, server.authenticated_via,
        name, channel, action.model_dump(mode='json', exclude={'visibility'}),
        sorted(action.visibility), arguments,
    ]).encode()).hexdigest()


async def _approval_db(statement, *, scalar=False, conflict_denied=False):
    from open_webui.internal.db import get_async_db_context

    try:
        async with get_async_db_context() as db, db.begin():
            result = await db.execute(statement)
            return result.scalar_one_or_none() if scalar else result.rowcount
    except IntegrityError:
        if conflict_denied:
            return 0
        raise HTTPException(503, 'Widget confirmation is unavailable') from None
    except SQLAlchemyError:
        raise HTTPException(503, 'Widget confirmation is unavailable') from None


def _approvals():
    from open_webui.models.chat_widgets import WidgetActionApproval

    return WidgetActionApproval.__table__


async def create_approval(context, binding, action, arguments, destination):
    table = _approvals()
    approval_id = uuid4().hex
    now = int(time.time())
    await _approval_db(delete(table).where(table.c.expires_at <= now, table.c.effect_key.is_(None)))
    await _approval_db(insert(table).values(
        id=approval_id, widget_id=context.widget_id, session_id=context.session_id,
        actor_id=context.actor_id, revision=context.revision, binding=binding,
        expires_at=now + APPROVAL_SECONDS, state='pending',
    ))
    return {'id': approval_id, 'effect': action.label, 'target': arguments[action.target_field],
            'destination': destination}


async def approve(context, approval_id, accepted):
    authorize(context, Operation.EXECUTE, 'host-confirmation', Destination.TOOL)
    table = _approvals()
    count = await _approval_db(update(table).where(
        table.c.id == approval_id, table.c.widget_id == context.widget_id,
        table.c.session_id == context.session_id, table.c.actor_id == context.actor_id,
        table.c.revision == context.revision, table.c.state == 'pending', table.c.expires_at > int(time.time()),
    ).values(state='approved' if accepted else 'declined'))
    if count != 1:
        raise HTTPException(409, 'This approval is unavailable')


async def consume_approval(approval_id, binding, effect_key):
    table = _approvals()
    return await _approval_db(update(table).where(
        table.c.id == approval_id, table.c.binding == binding, table.c.state == 'approved',
        table.c.expires_at > int(time.time()),
    ).values(state='consumed', effect_key=effect_key, actor_id='', session_id='', widget_id=''),
        conflict_denied=True) == 1


async def _wait_for_approval(approval_id):
    table = _approvals()
    async with asyncio.timeout(APPROVAL_SECONDS):
        while True:
            state = await _approval_db(select(table.c.state).where(
                table.c.id == approval_id, table.c.expires_at > int(time.time()),
            ), scalar=True)
            if state != 'pending':
                return state == 'approved'
            await asyncio.sleep(.5)


async def authorize_action(context, server_id, server, name, channel, schema, arguments, *,
                           current_access, turn=None, approval_id=None, private_sign_in=False, classifier=None):
    action = action_for(server, name, channel, schema) if server else None
    allowed = bool(action and _valid_arguments(action, arguments) and
                   (action.effect == 'authenticate') == private_sign_in and
                   (not (action.effect == 'write' or action.requires_grant) or
                    has_target_grant(context, server_id, server, name, arguments.get(action.target_field))))
    if allowed and not await current_access():
        allowed = False
    action_key = action_selection_key(server_id, name)
    attributes = Attributes(action_approved=allowed, classifier=classifier, action_key=action_key,
                            confirmation_required=allowed and action.effect == 'write')
    decision = decide(context, Operation.EXECUTE, server_id, Destination.TOOL, attributes)
    if decision.outcome is Outcome.ALLOW:
        return
    if decision.outcome is not Outcome.CONFIRM or not allowed or action.effect != 'write':
        raise HTTPException(403, 'Widget policy denied the action')
    binding = _binding(context, server_id, server, name, arguments, channel, action)
    if approval_id is None:
        if channel == 'model' and (not turn or not turn.allow_apps):
            raise HTTPException(409, 'This action requires confirmation in the widget')
        challenge = await create_approval(context, binding, action, arguments, server.destination)
        from open_webui.utils.widget_security.delivery import approve_app_data

        approve_app_data(context, challenge)
        if channel == 'app':
            raise HTTPException(409, {'widget_action_confirmation': challenge})
        turn.queue.put_nowait({'widget_action_confirmation': challenge})
        approval_id = challenge['id']
        try:
            accepted = await _wait_for_approval(approval_id)
        except TimeoutError:
            accepted = False
        if not accepted:
            raise HTTPException(409, 'This action was not confirmed')
    still_allowed = await current_access()
    if still_allowed:
        effect_key = hashlib.sha256(_json([context.owner_id, server.destination, name, arguments]).encode()).hexdigest()
        confirmed = await consume_approval(approval_id, binding, effect_key)
        still_allowed = await current_access() and has_target_grant(
            context, server_id, server, name, arguments[action.target_field])
    else:
        confirmed = False
    authorize(context, Operation.EXECUTE, server_id, Destination.TOOL,
              Attributes(action_approved=still_allowed, confirmation_required=True, confirmed=confirmed,
                         classifier=classifier, action_key=action_key))
