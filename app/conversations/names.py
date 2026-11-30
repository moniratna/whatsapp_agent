"""Conservative extraction of explicitly self-introduced customer names."""

import re

_CONTEXT_SUFFIX = re.compile(r"\s+for\s+(?:your\s+)?reference\b.*$", re.IGNORECASE)


def clean_stored_customer_name(name: str) -> str:
    """Remove a common non-name phrase accidentally captured after an introduction."""
    return _CONTEXT_SUFFIX.sub("", name).strip()
