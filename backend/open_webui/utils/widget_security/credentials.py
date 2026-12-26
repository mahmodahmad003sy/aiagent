"""Local credential checks for the public widget, independent of private form values."""

import re

from open_webui.utils.widget_security.identity import PRIVATE_SIGN_IN_REQUIRED

_MAX_SCAN_CHARS = 65_536
_CREDENTIAL = r'(?:password|passwd|passcode|otp(?:[ _-]?code)?|(?:one[ -]time|verification|2fa|mfa) (?:code|password)|api[ _-]?key|access[ _-]?token|pin)'
_LABELED_SECRET = re.compile(rf'\b{_CREDENTIAL}\s*["\']?\s*(?::|=|\bis\b)\s*["\']?\S', re.I)
_ARABIC_LABELED_SECRET = re.compile(r'(?:كلمة\s+(?:المرور|السر)|رمز\s+(?:التحقق|الدخول))\s*(?::|=|\bهو\b|\bهي\b)\s*\S')
_TOKEN = re.compile(r'\b(?:sk-[A-Za-z0-9_-]{16,}|(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b')
_SOLICITATION = re.compile(
    rf'\b(?:send|share|enter|provide|paste|type|give|tell|submit)\s+'
    rf'(?:(?:me|us|your|the|a|an|valid|current|account|odoo)\s+){{0,5}}{_CREDENTIAL}\b', re.I,
)
_AUTH_NAME = re.compile(r'(?:^|[_-])(?:login|log[_-]?in|sign[_-]?in|authenticate|verify[_-]?(?:otp|pin|code)|submit[_-]?otp)(?:$|[_-])', re.I)
_SECRET_FIELD = re.compile(r'^(?:password|passwd|passcode|otp(?:[_-]?code)?|pin|api[_-]?key|access[_-]?token)$', re.I)


def contains_likely_secret(text: str, *, private_tools: bool = False) -> bool:
    return bool(_LABELED_SECRET.search(text) or _ARABIC_LABELED_SECRET.search(text) or _TOKEN.search(text)
                or (private_tools and re.fullmatch(r'\d{6,8}', text.strip())))


def requests_chat_credentials(text: str) -> bool:
    if len(text) > _MAX_SCAN_CHARS:
        return True
    for match in _SOLICITATION.finditer(text):
        # Privacy guidance may contain the same verb and credential noun.
        prefix = text[max(0, match.start() - 24):match.start()].lower()
        if not re.search(r"(?:don't|do not|never|not|avoid)\s+$", prefix):
            return True
    return False


def is_credential_tool(name: str, fields=()) -> bool:
    return bool(_AUTH_NAME.search(name) or any(_SECRET_FIELD.fullmatch(str(field)) for field in fields))


def safe_widget_text(text: str) -> str:
    return PRIVATE_SIGN_IN_REQUIRED if requests_chat_credentials(text) else text
