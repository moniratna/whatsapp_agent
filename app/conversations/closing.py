"""Small, conservative rules for ending an intake conversation."""

import re


def is_closing_acknowledgement(text: str) -> bool:
    return bool(re.fullmatch(
        r"(?:ok(?:ay)?(?:\s+(?:thanks|thank you))?|thanks|thank you|thank you so much|sure|got it|great|perfect)[\s.!🙏👍]*",
        text.strip(), re.IGNORECASE,
    ))


def is_finished_statement(text: str) -> bool:
    return bool(re.search(
        r"\b(?:nothing (?:else|more|from my side|right now)|that(?:'s| is) all|i(?:'m| am) done|no more (?:questions|details))\b",
        text, re.IGNORECASE,
    ))
