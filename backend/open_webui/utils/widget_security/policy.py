"""Validated policy input and the closed decision vocabulary."""

import os
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, AfterValidator


class Operation(StrEnum):
    ACCEPT_MESSAGE = 'accept_message'
    READ_RESOURCE = 'read_resource'
    CONNECT = 'connect'
    STORE = 'store'
    INDEX = 'index'
    SEND_MODEL = 'send_model'
    EXECUTE = 'execute'
    RELEASE = 'release'
    END_SESSION = 'end_session'


class Outcome(StrEnum):
    ALLOW = 'allow'
    DENY = 'deny'
    CLARIFY = 'clarify'
    CONFIRM = 'confirm'
    QUARANTINE = 'quarantine'
    LIMIT = 'limit'


class ClassifierMode(StrEnum):
    ENFORCE = 'enforce'
    OBSERVE = 'observe'


class ContentFinding(StrEnum):
    CLEAR = 'allow'
    DENY = 'deny'
    CLARIFY = 'clarify'
    QUARANTINE = 'quarantine'
    UNAVAILABLE = 'unavailable'


class RestrictableOperation(StrEnum):
    ACCEPT_MESSAGE = Operation.ACCEPT_MESSAGE
    SEND_MODEL = Operation.SEND_MODEL
    EXECUTE = Operation.EXECUTE
    READ_RESOURCE = Operation.READ_RESOURCE
    CONNECT = Operation.CONNECT
    INDEX = Operation.INDEX


RESTRICTABLE_OPERATIONS = frozenset(RestrictableOperation)
PLATFORM_REVISION = 3
PLATFORM_MESSAGE_LIMIT = 20_000
PLATFORM_TURN_RATE = 60
CLASSIFIER_MODE = ClassifierMode(os.getenv('WIDGET_CLASSIFIER_MODE', ClassifierMode.ENFORCE))


Topic = Annotated[str, Field(strict=True, min_length=1, max_length=48, pattern=r'^[a-z][a-z0-9_-]*$')]
Jurisdiction = Annotated[str, Field(strict=True, pattern=r'^[A-Z]{2}(?:-[A-Z0-9]{1,6})?$')]
SelectionKey = Annotated[str, Field(strict=True, pattern=r'^[0-9a-f]{64}$')]


def plain_notice(value):
    from open_webui.utils.widget_security.credentials import contains_likely_secret

    if any(ord(char) < 32 or ord(char) == 127 for char in value) or contains_likely_secret(value):
        raise ValueError('Use plain text without credentials')
    return value


Notice = Annotated[str, Field(strict=True, min_length=1, max_length=200), AfterValidator(plain_notice)]


class ScopeNotices(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    refusal_en: Notice | None = None
    refusal_ar: Notice | None = None
    clarification_en: Notice | None = None
    clarification_ar: Notice | None = None


class PolicyOverride(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    allowed_operations: frozenset[RestrictableOperation] | None = None
    max_message_chars: Annotated[int, Field(strict=True, gt=0, le=PLATFORM_MESSAGE_LIMIT)] | None = None
    allowed_topics: Annotated[frozenset[Topic], Field(max_length=32)] | None = None
    allowed_jurisdictions: Annotated[frozenset[Jurisdiction], Field(max_length=16)] | None = None
    allowed_knowledge_items: Annotated[frozenset[SelectionKey], Field(max_length=256)] | None = None
    allowed_actions: Annotated[frozenset[SelectionKey], Field(max_length=128)] | None = None
    max_turns_per_minute: Annotated[int, Field(strict=True, gt=0, le=PLATFORM_TURN_RATE)] | None = None
    scope_notices: ScopeNotices | None = None

    @property
    def requires_scope(self) -> bool:
        return self.allowed_topics is not None or self.allowed_jurisdictions is not None


class ClassifierDecision(BaseModel):
    """The only data accepted from a new classifier. Free-form reasons stay out of decisions."""

    model_config = ConfigDict(extra='forbid', frozen=True)

    outcome: Outcome
