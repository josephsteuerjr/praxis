"""One literal, authored window message per case report or interim notice."""
from core.secrets import credential_floor


def validate_text(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or '\0' in text:
        raise ValueError('invalid_report_text')
    try:
        units = len(text.encode('utf-16-le')) // 2
    except UnicodeEncodeError:
        raise ValueError('invalid_report_text') from None
    if units > 3800 or credential_floor(text):
        raise ValueError('invalid_report_text')
