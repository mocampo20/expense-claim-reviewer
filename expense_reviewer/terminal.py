"""Printing untrusted text."""


def safe_text(text: str, width: int | None = None) -> str:
    """Make untrusted text safe to print: no control or direction characters."""
    cleaned = "".join(ch if ch.isprintable() else "?" for ch in text)
    if width is not None and len(cleaned) > width:
        cleaned = cleaned[: width - 3] + "..."
    return cleaned
