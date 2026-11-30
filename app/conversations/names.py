"""Conservative extraction of explicitly self-introduced customer names."""

import re

_INTRO = re.compile(r"\b(?:my name is|call me|i am|i['’]m)\s+", re.IGNORECASE)
_STOP_WORDS = {
    "a", "an", "the", "looking", "interested", "planning", "searching", "thinking",
    "buying", "selling", "renting", "investing", "trying", "ready", "here", "from",
    "not", "new", "sure", "fine", "good", "sorry", "done", "okay", "in", "at", "on",
    "keen", "hoping", "wondering", "considering", "available", "currently", "also",
}


def explicit_customer_name(text: str) -> str | None:
    match = _INTRO.search(text)
    if match is None:
        return None
    remainder = text[match.end():]
    candidate = re.split(
        r"[,;.!?\n]|\s+(?:and|but|from|need|want|looking|interested|here|based)\b",
        remainder, maxsplit=1, flags=re.IGNORECASE,
    )[0].strip()
    words = candidate.split()
    if not 1 <= len(words) <= 3 or len(candidate) > 80:
        return None
    if any(word.casefold().strip("-'") in _STOP_WORDS for word in words):
        return None
    if not all(re.fullmatch(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", word) for word in words):
        return None
    return candidate
