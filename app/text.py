"""Plain text helpers that know nothing of Telegram."""


def shortened(text: str, limit: int) -> str:
    """The text itself, or its beginning with an ellipsis: `limit` characters at most."""
    return text if len(text) <= limit else text[: limit - 1] + "…"
