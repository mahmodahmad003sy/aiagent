"""Worker integration for an approved local widget detector service."""

from contextlib import asynccontextmanager
from ipaddress import ip_address
import json
import logging
import os

import aiohttp
from pydantic import ValidationError
from yarl import URL

from open_webui.utils.widget_security import classification
from open_webui.utils.widget_security.classification import DetectorUnavailable, Detectors, Moderation, ScopeResult

log = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 16 * 1024


class DetectorService:
    def __init__(self, base_url, session):
        self.base_url = base_url
        self.session = session

    async def _check(self, operation, payload):
        try:
            async with self.session.post(self.base_url / operation, json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    raise DetectorUnavailable(f'{operation} returned HTTP {response.status}')
                if response.content_type != 'application/json':
                    raise DetectorUnavailable(f'{operation} returned a non-JSON response')
                body = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise DetectorUnavailable(f'{operation} response exceeded its size limit')
                return json.loads(body)
        except TimeoutError:
            raise DetectorUnavailable(f'{operation} provider timed out') from None
        except aiohttp.ClientConnectionError:
            raise DetectorUnavailable(f'{operation} provider connection failed') from None
        except aiohttp.ClientError:
            raise DetectorUnavailable(f'{operation} provider transport failed') from None
        except (ValueError, RecursionError):
            raise DetectorUnavailable(f'{operation} returned invalid JSON') from None

    async def moderation(self, text):
        result = await self._check('moderation', {'text': text})
        try:
            return Moderation(result['decision'])
        except (KeyError, TypeError, ValueError):
            raise DetectorUnavailable('moderation returned an invalid decision') from None

    async def injection_batch(self, windows):
        result = await self._check('injection', {'windows': windows})
        return result.get('flags') if isinstance(result, dict) else None

    async def sensitive_data(self, text):
        result = await self._check('sensitive-data', {'text': text})
        sensitive = result.get('sensitive') if isinstance(result, dict) else None
        if type(sensitive) is not bool:
            raise DetectorUnavailable('sensitive-data returned an invalid decision')
        return sensitive

    async def scope(self, request):
        result = await self._check('scope', {
            'allowed_topics': request.allowed_topics,
            'allowed_jurisdictions': request.allowed_jurisdictions,
            'text': request.text,
            'previous_scope': request.previous_scope.model_dump(mode='json') if request.previous_scope else None,
            'is_answer': request.is_answer,
        })
        try:
            return ScopeResult.model_validate(result)
        except ValidationError:
            raise DetectorUnavailable('scope returned invalid labels') from None


@asynccontextmanager
async def configure_widget_detectors():
    raw_url = os.getenv('WIDGET_DETECTOR_URL', '').strip()
    if not raw_url:
        log.info('WIDGET_DETECTOR_URL is unset; mandatory widget classification is unavailable')
        yield
        return

    try:
        base_url = URL(raw_url)
        if (base_url.scheme not in {'http', 'https'} or not ip_address(base_url.raw_host or '').is_loopback
                or base_url.port == 0 or base_url.user is not None or base_url.password is not None
                or base_url.query_string or base_url.fragment):
            raise ValueError
        base_url = base_url.with_path(base_url.path.rstrip('/'))
    except ValueError:
        log.error('Invalid WIDGET_DETECTOR_URL; expected an HTTP(S) URL with a literal loopback address')
        yield
        return
    try:
        check_seconds = float(os.getenv('WIDGET_DETECTOR_TIMEOUT_SECONDS', str(classification.CHECK_SECONDS)))
        if not 0 < check_seconds <= 15:
            raise ValueError
    except ValueError:
        log.error('Invalid WIDGET_DETECTOR_TIMEOUT_SECONDS; expected a number greater than 0 and at most 15')
        yield
        return

    token = os.getenv('WIDGET_DETECTOR_TOKEN', '').strip()
    if any(not 33 <= ord(char) <= 126 for char in token):
        log.error('Invalid WIDGET_DETECTOR_TOKEN; expected a bearer token without whitespace')
        yield
        return

    async with aiohttp.ClientSession(
        # The evaluator owns the full deadline across all calls in one assessment.
        timeout=aiohttp.ClientTimeout(total=None, connect=min(2, check_seconds)),
        headers={'Authorization': f'Bearer {token}'} if token else None,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        skip_auto_headers={'Accept-Encoding'},
        trust_env=False,
    ) as session:
        service = DetectorService(base_url, session)
        previous = classification.detectors
        classification.detectors = Detectors(
            moderation=service.moderation,
            sensitive_data=service.sensitive_data,
            scope=service.scope,
            injection_batch=service.injection_batch,
            check_seconds=check_seconds,
        )
        log.info('Registered local widget detectors with a %.2f-second classification deadline', check_seconds)
        try:
            yield
        finally:
            classification.detectors = previous
