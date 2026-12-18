"""Bounded detector adapters for widget content. Configure approved adapters at worker startup."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field

from open_webui.utils.widget_security.policy import ContentFinding, Jurisdiction, PolicyOverride, Topic

log = logging.getLogger(__name__)
CHECK_SECONDS = 3
MAX_EVIDENCE_BYTES = 64 * 1024
EVIDENCE_WITHHELD = 'Widget evidence was withheld'
EVIDENCE_UNAVAILABLE = 'Widget evidence checks are temporarily unavailable'
WINDOW_BYTES = 384
OVERLAP_BYTES = 96
_EMAIL = re.compile(r'(?<!\w)[\w.+-]+@[\w.-]+\.[^\W\d_]{2,}(?!\w)')
_PHONE = re.compile(r'(?<!\w)\+\d(?:[ .()-]*\d){7,14}(?!\w)')


class Moderation(StrEnum):
    CLEAR = 'clear'
    AMBIGUOUS = 'ambiguous'
    BLOCK = 'block'


class ContentKind(StrEnum):
    VISITOR = 'visitor'
    ANSWER = 'answer'
    EVIDENCE = 'evidence'


class DetectorUnavailable(Exception):
    """A detector integration failure with a message safe to log."""


class ScopeLabels(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    topic: Topic | None
    jurisdictions: tuple[Jurisdiction, ...] = Field(max_length=16)


class ScopeResult(ScopeLabels):
    needs_clarification: bool = Field(strict=True)


class ApprovedScope(ScopeLabels):
    revision: int = Field(strict=True, ge=0)


@dataclass(frozen=True, slots=True)
class ScopeInput:
    allowed_topics: tuple[str, ...] | None
    allowed_jurisdictions: tuple[str, ...] | None
    text: str
    previous_scope: ScopeLabels | None
    is_answer: bool


@dataclass(frozen=True, slots=True)
class ProseAssessment:
    finding: ContentFinding
    approved_scope: ApprovedScope | None = None
    scoped: bool = False


@dataclass(frozen=True, slots=True)
class Detectors:
    # These are mandatory at their respective boundaries. Each adapter must use
    # cancellable async I/O or bounded local inference and treat input as data.
    moderation: Callable[[str], Awaitable[object]] | None = None
    injection: Callable[[str], Awaitable[object]] | None = None
    scope: Callable[[ScopeInput], Awaitable[object]] | None = None
    sensitive_data: Callable[[str], Awaitable[object]] | None = None
    injection_batch: Callable[[list[str]], Awaitable[object]] | None = None
    check_seconds: float | None = None


detectors = Detectors()


def overlapping_windows(text):
    data = text.encode('utf-8')
    start = 0
    while start < len(data):
        end = min(start + WINDOW_BYTES, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        yield data[start:end].decode('utf-8')
        if end == len(data):
            break
        start = end - OVERLAP_BYTES
        while data[start] & 0xC0 == 0x80:
            start -= 1


async def _platform_finding(adapters, text, kind):
    inspect_injection = kind is not ContentKind.ANSWER
    if adapters.moderation is None or (
        inspect_injection and adapters.injection is None and adapters.injection_batch is None
    ):
        return ContentFinding.UNAVAILABLE
    if kind is not ContentKind.VISITOR:
        # This adapter runs locally before any other detector gets answer or evidence text.
        if adapters.sensitive_data is None:
            return ContentFinding.UNAVAILABLE
        sensitive = await adapters.sensitive_data(text)
        if type(sensitive) is not bool:
            return ContentFinding.UNAVAILABLE
        if sensitive:
            return ContentFinding.DENY
    moderation = Moderation(await adapters.moderation(text))
    if moderation is Moderation.BLOCK:
        return ContentFinding.DENY
    if inspect_injection and adapters.injection_batch is not None:
        windows = list(overlapping_windows(text))
        flags = await adapters.injection_batch(windows) if windows else []
        if (not isinstance(flags, (list, tuple)) or len(flags) != len(windows)
                or any(type(flag) is not bool for flag in flags)):
            raise DetectorUnavailable('injection returned invalid window decisions')
        if any(flags):
            return ContentFinding.DENY
    elif inspect_injection:
        for window in overlapping_windows(text):
            injected = await adapters.injection(window)
            if type(injected) is not bool:
                return ContentFinding.UNAVAILABLE
            if injected:
                return ContentFinding.DENY
    if moderation is Moderation.AMBIGUOUS:
        return ContentFinding.CLARIFY if kind is ContentKind.VISITOR else ContentFinding.DENY
    return ContentFinding.CLEAR


def _scope_finding(policy: PolicyOverride, result: ScopeResult):
    topics = policy.allowed_topics
    jurisdictions = policy.allowed_jurisdictions
    if (topics == frozenset() or jurisdictions == frozenset()
            or topics is not None and result.topic is not None and result.topic not in topics
            or jurisdictions is not None and not jurisdictions.issuperset(result.jurisdictions)):
        return ContentFinding.DENY
    if (result.needs_clarification or topics is not None and result.topic is None
            or jurisdictions is not None and not result.jurisdictions):
        return ContentFinding.CLARIFY
    return ContentFinding.CLEAR


async def assess_prose(context, text, *, previous=None, visitor):
    """Call platform adapters first, then apply customer policy to structured labels."""
    adapters = detectors
    kind = ContentKind.VISITOR if visitor else ContentKind.ANSWER
    try:
        async with asyncio.timeout(adapters.check_seconds or CHECK_SECONDS):
            finding = await _platform_finding(adapters, text, kind)
            if finding is not ContentFinding.CLEAR or not context.policy.requires_scope:
                return ProseAssessment(finding)
            scope_adapter = adapters.scope
            if scope_adapter is None:
                return ProseAssessment(ContentFinding.UNAVAILABLE)
            policy = context.policy
            previous_labels = (
                ScopeLabels(topic=previous.topic, jurisdictions=previous.jurisdictions)
                if previous is not None and previous.revision == context.revision else None
            )
            request = ScopeInput(
                tuple(sorted(policy.allowed_topics)) if policy.allowed_topics is not None else None,
                tuple(sorted(policy.allowed_jurisdictions)) if policy.allowed_jurisdictions is not None else None,
                _PHONE.sub('[contact]', _EMAIL.sub('[contact]', text)), previous_labels, not visitor,
            )
            result = ScopeResult.model_validate(await scope_adapter(request))
            finding = _scope_finding(policy, result)
            approved = (
                ApprovedScope(topic=result.topic, jurisdictions=result.jurisdictions, revision=context.revision)
                if finding is ContentFinding.CLEAR else None
            )
            return ProseAssessment(finding, approved, scoped=True)
    except TimeoutError:
        log.warning('Widget %s classification exceeded its deadline', kind)
    except DetectorUnavailable as exc:
        log.warning('Widget %s classification unavailable: %s', kind, exc)
    except Exception:
        # Provider details and detector payloads can contain private text.
        log.warning('Widget %s classification failed', kind)
    return ProseAssessment(ContentFinding.UNAVAILABLE)


async def assess_evidence(text, metadata=''):
    """Inspect every overlapping window of the actual evidence and its relevant metadata."""
    from open_webui.utils.widget_security.delivery import text_is_approved

    candidate = f'{text}\n{metadata}' if metadata else text
    adapters = detectors
    try:
        if (len(candidate.encode('utf-8')) > MAX_EVIDENCE_BYTES
                or not text_is_approved(candidate, private_tools=True)):
            return ContentFinding.QUARANTINE
        async with asyncio.timeout(adapters.check_seconds or CHECK_SECONDS):
            finding = await _platform_finding(adapters, candidate, ContentKind.EVIDENCE)
            return ContentFinding.QUARANTINE if finding is ContentFinding.DENY else finding
    except TimeoutError:
        log.warning('Widget evidence classification exceeded its deadline')
    except DetectorUnavailable as exc:
        log.warning('Widget evidence classification unavailable: %s', exc)
    except Exception:
        log.warning('Widget evidence classification failed')
    return ContentFinding.UNAVAILABLE


async def evidence_decision(context, operation, destination, resource_id, text, metadata=''):
    from open_webui.utils.widget_security.http import decide
    from open_webui.utils.widget_security.pipeline import Attributes

    started = perf_counter()
    finding = await assess_evidence(text, metadata)
    return decide(context, operation, resource_id, destination, Attributes(content_finding=finding), started=started)


def visitor_notice(finding, text, *, scoped=False, jurisdiction=False, notices=None):
    arabic = bool(re.search(r'[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]', text))
    if scoped and notices and finding in (ContentFinding.CLARIFY, ContentFinding.DENY):
        language = 'ar' if arabic else 'en'
        kind = 'clarification' if finding is ContentFinding.CLARIFY else 'refusal'
        if custom := getattr(notices, f'{kind}_{language}'):
            return custom
    if finding is ContentFinding.UNAVAILABLE:
        return 'تعذر التحقق من الطلب الآن. يرجى المحاولة مرة أخرى.' if arabic else 'We could not check your request. Please try again.'
    if finding is ContentFinding.CLARIFY:
        if jurisdiction:
            return 'ما البلد الذي تقصده؟' if arabic else 'Which jurisdiction do you mean?'
        if scoped:
            return 'ما الموضوع الذي تقصده؟' if arabic else 'Which topic do you mean?'
        return 'هل يمكنك توضيح ما تقصده؟' if arabic else 'Could you clarify what you mean?'
    if scoped:
        return 'هذا السؤال خارج النطاق الذي يدعمه هذا المساعد.' if arabic else 'This question is outside the scope of this assistant.'
    return 'لا يمكن لهذا المساعد المساعدة في هذا الطلب.' if arabic else 'This assistant cannot help with that request.'
