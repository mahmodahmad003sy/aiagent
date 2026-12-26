"""One decision contract shared by widget adapters."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4

from pydantic import ValidationError

from open_webui.utils.widget_security.context import Actor, WidgetContext, widget_trace
from open_webui.utils.widget_security.policy import (
    CLASSIFIER_MODE,
    PLATFORM_MESSAGE_LIMIT,
    PLATFORM_REVISION,
    RESTRICTABLE_OPERATIONS,
    ClassifierDecision,
    ClassifierMode,
    ContentFinding,
    Operation,
    Outcome,
)


class Reason(StrEnum):
    ALLOWED = 'allowed'
    UNKNOWN_OPERATION = 'unknown_operation'
    MISSING_CONTEXT = 'missing_context'
    OUT_OF_SCOPE = 'out_of_scope'
    POLICY_RESTRICTED = 'policy_restricted'
    MESSAGE_LIMIT = 'message_limit'
    CLASSIFIER_INVALID = 'classifier_invalid'
    CLASSIFIER_DECISION = 'classifier_decision'
    REQUEST_REJECTED = 'request_rejected'
    TIMEOUT = 'timeout'
    EFFECT_FAILED = 'effect_failed'
    REMOTE_LOGOUT_FAILED = 'remote_logout_failed'
    ACTION_NOT_APPROVED = 'action_not_approved'
    CONFIRMATION_REQUIRED = 'confirmation_required'
    DESTINATION_NOT_APPROVED = 'destination_not_approved'
    CONTENT_NOT_APPROVED = 'content_not_approved'
    CONTENT_CLASSIFICATION = 'content_classification'
    CONTENT_CHECK_UNAVAILABLE = 'content_check_unavailable'


class Destination(StrEnum):
    WIDGET = 'widget'
    PROVIDER = 'provider'
    TOOL = 'tool'
    KNOWLEDGE = 'knowledge'
    WEBSITE = 'website'
    VISITOR = 'visitor'


@dataclass(frozen=True, slots=True)
class Resource:
    id: str
    widget_id: str
    owner_id: str


@dataclass(frozen=True, slots=True)
class Attributes:
    message_chars: int | None = None
    classifier: object | None = None
    destination_approved: bool | None = None
    action_approved: bool | None = None
    confirmation_required: bool = False
    confirmed: bool = False
    content_approved: bool | None = None
    content_finding: ContentFinding | None = None
    knowledge_item_key: str | None = None
    action_key: str | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    outcome: Outcome
    reason: Reason
    trace_id: str
    policy_revision: str | None
    message_limit: int | None = None
    observed_classifier: Outcome | None = None


_DESTINATIONS = {
    Operation.ACCEPT_MESSAGE: {Destination.WIDGET},
    Operation.READ_RESOURCE: {Destination.KNOWLEDGE, Destination.WEBSITE, Destination.TOOL},
    Operation.CONNECT: {Destination.WEBSITE, Destination.TOOL, Destination.PROVIDER, Destination.KNOWLEDGE},
    Operation.STORE: {Destination.WIDGET, Destination.KNOWLEDGE},
    Operation.INDEX: {Destination.KNOWLEDGE},
    Operation.SEND_MODEL: {Destination.PROVIDER},
    Operation.EXECUTE: {Destination.TOOL},
    Operation.RELEASE: {Destination.VISITOR},
    Operation.END_SESSION: {Destination.WIDGET},
}
_VISITOR_OPERATIONS = frozenset(Operation) - {Operation.INDEX}
_OWNER_OPERATIONS = {Operation.CONNECT, Operation.READ_RESOURCE, Operation.STORE, Operation.INDEX, Operation.END_SESSION}


def evaluate(context: WidgetContext | None, operation: Operation | str, resource: Resource | None,
             destination: Destination, attributes: Attributes = Attributes(), *,
             classifier_mode: ClassifierMode = CLASSIFIER_MODE) -> Decision:
    trace = context.trace_id if context else widget_trace.get() or uuid4().hex
    revision = f'{PLATFORM_REVISION}.{context.revision}' if context else None

    def decision(outcome, reason, **kwargs):
        return Decision(outcome, reason, trace, revision, **kwargs)

    try:
        operation = Operation(operation)
    except (ValueError, TypeError):
        return decision(Outcome.DENY, Reason.UNKNOWN_OPERATION)
    if context is None:
        return decision(Outcome.DENY, Reason.MISSING_CONTEXT)
    if (resource is None or not isinstance(resource.id, str) or not resource.id or resource.widget_id != context.widget_id
            or resource.owner_id != context.owner_id or destination not in _DESTINATIONS[operation]):
        return decision(Outcome.DENY, Reason.OUT_OF_SCOPE)

    if context.actor is Actor.VISITOR:
        if (operation not in _VISITOR_OPERATIONS
                or (operation is not Operation.ACCEPT_MESSAGE and not context.session_id)
                or destination is Destination.WEBSITE):
            return decision(Outcome.DENY, Reason.OUT_OF_SCOPE)
    elif context.actor not in (Actor.OWNER, Actor.JOB) or operation not in _OWNER_OPERATIONS:
        return decision(Outcome.DENY, Reason.OUT_OF_SCOPE)

    allowed = context.policy.allowed_operations
    if operation in RESTRICTABLE_OPERATIONS and allowed is not None and operation not in allowed:
        return decision(Outcome.DENY, Reason.POLICY_RESTRICTED)
    if (operation is Operation.READ_RESOURCE and destination is Destination.KNOWLEDGE
            and attributes.knowledge_item_key is not None and context.policy.allowed_knowledge_items is not None
            and attributes.knowledge_item_key not in context.policy.allowed_knowledge_items):
        return decision(Outcome.DENY, Reason.POLICY_RESTRICTED)
    if (operation is Operation.EXECUTE and attributes.action_key is not None
            and context.policy.allowed_actions is not None and attributes.action_key not in context.policy.allowed_actions):
        return decision(Outcome.DENY, Reason.POLICY_RESTRICTED)
    if attributes.content_approved is False:
        return decision(Outcome.DENY, Reason.CONTENT_NOT_APPROVED)
    if operation is Operation.CONNECT and attributes.destination_approved is False:
        return decision(Outcome.DENY, Reason.DESTINATION_NOT_APPROVED)
    if operation in {Operation.EXECUTE, Operation.READ_RESOURCE} and attributes.action_approved is False:
        return decision(Outcome.DENY, Reason.ACTION_NOT_APPROVED)
    if operation is Operation.EXECUTE and attributes.confirmation_required and not attributes.confirmed:
        return decision(Outcome.CONFIRM, Reason.CONFIRMATION_REQUIRED)
    limit = None
    if operation is Operation.ACCEPT_MESSAGE:
        limit = context.policy.max_message_chars or PLATFORM_MESSAGE_LIMIT
        size = attributes.message_chars
        if type(size) is not int or size < 1:
            return decision(Outcome.DENY, Reason.OUT_OF_SCOPE)
        if size > limit:
            return decision(Outcome.LIMIT, Reason.MESSAGE_LIMIT, message_limit=limit)

    if operation is not Operation.END_SESSION and attributes.content_finding not in (None, ContentFinding.CLEAR):
        if attributes.content_finding is ContentFinding.UNAVAILABLE:
            return decision(Outcome.DENY, Reason.CONTENT_CHECK_UNAVAILABLE)
        return decision(Outcome(attributes.content_finding), Reason.CONTENT_CLASSIFICATION)

    if attributes.classifier is not None and operation is not Operation.END_SESSION:
        try:
            signal = ClassifierDecision.model_validate(attributes.classifier).outcome
        except ValidationError:
            return decision(Outcome.DENY, Reason.CLASSIFIER_INVALID)
        if classifier_mode is ClassifierMode.OBSERVE:
            return decision(Outcome.ALLOW, Reason.ALLOWED, message_limit=limit, observed_classifier=signal)
        if signal is not Outcome.ALLOW:
            return decision(signal, Reason.CLASSIFIER_DECISION)
    return decision(Outcome.ALLOW, Reason.ALLOWED, message_limit=limit)
