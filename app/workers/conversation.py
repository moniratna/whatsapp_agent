from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import Settings
from app.conversations.outbound import enqueue_outbound_message
from app.conversations.names import clean_stored_customer_name
from app.db.models import (
    AdminContextNote,
    AgentRun,
    AgentRunDraft,
    AiRolloutAllowlist,
    AuditEvent,
    ClientContext,
    Contact,
    ContextFact,
    Conversation,
    ConversationMemory,
    HandoverCase,
    IntegrationEvent,
    Message,
    PortfolioAsset,
    PropertyRequirement,
    RuntimeControl,
)
from app.integrations.bedrock.provider import (
    LlmPort,
    ProposedFact,
    is_rental_transaction_intent,
)
from app.skills.loader import load_skills, select_skill

logger = logging.getLogger("whatsapp_assistant.conversation_worker")
_MEMORY_BATCH_MAX_MESSAGES = 40
_MEMORY_BATCH_MAX_CHARACTERS = 16_000
_MEMORY_BATCHES_PER_EVENT = 3
_MEMORY_SUMMARY_MAX_CHARACTERS = 6_000
_EXPLICIT_TIMING_RE = re.compile(
    r"\b(?:today|tomorrow|asap|immediately|this (?:week|month|year|weekend)|"
    r"next (?:week|month|year|weekend)|end of (?:this|next|the) (?:week|month|year)|"
    r"(?:in|within|after|before|by)\s+(?:\d+|one|two|three|four|five|six|seven|"
    r"eight|nine|ten|a|an|few|several)\s+"
    r"(?:days?|weeks?|months?|years?)|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+\d{1,2}(?:,?\s+\d{4})?)\b",
    re.IGNORECASE,
)


def _handover_reason_fields(reason: str | None) -> tuple[str, str | None]:
    value = (reason or "").strip()
    if value and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value):
        return value, None
    return "model_handover", value[:2000] or None


def _requirement_missing_core_fields(requirement: PropertyRequirement) -> list[str]:
    if requirement.transaction_type == "sell":
        missing = []
        if not requirement.locations:
            missing.append("location")
        if not requirement.property_type:
            missing.append("property type")
        if requirement.budget_min is None and requirement.budget_max is None:
            missing.append("asking price")
        if not requirement.timing_text:
            missing.append("timing")
        preferences = requirement.preferences or {}
        if not any(preferences.get(key) for key in (
            "ownership_status", "ownership", "owner", "is_owner", "authorized_representative"
        )):
            missing.append("ownership or authorization")
        return missing
    missing: list[str] = []
    if not requirement.purpose:
        missing.append("purpose")
    if not requirement.locations:
        missing.append("location")
    if not requirement.property_type:
        missing.append("property type")
    bedroom_preferences = requirement.preferences or {}
    property_type = (requirement.property_type or "").casefold()
    bedroom_required = not any(term in property_type for term in ("plot", "land"))
    bedroom_configuration = bedroom_preferences.get("bedroom_configuration")
    has_textual_bedroom_configuration = (
        isinstance(bedroom_configuration, str)
        and bool(bedroom_configuration.strip())
        and not any(character.isdigit() for character in bedroom_configuration)
    )
    if (
        bedroom_required
        and requirement.bedrooms_min is None
        and requirement.bedrooms_max is None
        and not has_textual_bedroom_configuration
    ):
        missing.append("bedroom configuration")
    if requirement.budget_min is None and requirement.budget_max is None:
        missing.append("budget")
    if not requirement.timing_text:
        missing.append("timing")
    practical_preferences = {
        key: value
        for key, value in (requirement.preferences or {}).items()
        if key not in {"bedroom_configuration", "bedrooms", "bhk", "rooms"}
    }
    if not practical_preferences and not requirement.notes:
        missing.append("amenities or practical preferences")
    return missing


def _seller_closing_response(
    inbound: str, previous_question: str, missing: list[str]
) -> tuple[str, bool] | None:
    """Handle a seller's next-step question or answer to an amenities question."""
    text = inbound.strip().casefold()
    if re.search(
        r"\b(?:stop|unsubscribe|cancel|quit|human|agent|person|call me|no more|"
        r"nothing else|that is all|that's all|i(?:'m| am) done)\b", text
    ):
        return None
    next_steps = bool(re.fullmatch(
        r"(?:what(?:'s| is| will be| are)? (?:the )?(?:next step|next steps|next)|what happens next)\s*[?.!]*",
        text,
    ))
    amenities_answer = (
        "?" not in inbound
        and "?" in previous_question
        and bool(re.search(r"\b(?:amenities|amenity|features|practical preferences)\b", previous_question, re.I))
    )
    if not next_steps and not amenities_answer:
        return None
    questions = {
        "location": "Where is the property located?",
        "property type": "What type of property are you selling?",
        "asking price": "What asking price are you hoping for?",
        "timing": "When are you hoping to sell?",
        "ownership or authorization": "Are you the owner or an authorized representative?",
    }
    if missing:
        intro = (
            "I’ve recorded what you’ve shared. I haven’t scheduled a viewing or follow-up. "
            if next_steps else "Thanks for sharing those details. "
        )
        return intro + questions[missing[0]], False
    if next_steps:
        return (
            "I’ve recorded the sale details. I haven’t scheduled a viewing or follow-up. "
            "If you’d like to discuss next steps with a team member, please let me know.",
            True,
        )
    return (
        "Thank you, I’ve recorded the sale details you shared. "
        "If you’d like to discuss next steps with a team member, please let me know.",
        True,
    )


def _buyer_targeted_followup(
    response: str | None, inbound: str, missing: list[str], *, close: bool
) -> str | None:
    """Replace a generic buyer follow-up only when core details are still missing."""
    if not response or close:
        return response
    text = response.casefold().strip()
    generic = re.search(r"\bwhat else (?:would you like (?:me )?to know|can you (?:tell|share)|should i know)\b", text)
    if not generic or text.count("?") > 1:
        return response
    customer = inbound.casefold().strip()
    vague_question = re.fullmatch(r"what else (?:is possible|can (?:i|you) (?:share|tell you))\s*[?.!]*", customer)
    if "?" in inbound and not vague_question:
        return response
    if re.search(r"\b(?:stop|unsubscribe|quit|cancel|no more|that's all|that is all|nothing else|speak to|talk to)\b", customer):
        return response
    if "budget" in missing:
        return "Thanks for sharing those details. What is your approximate budget for the purchase?"
    if "timing" in missing:
        return "When are you hoping to buy or move into your new home?"
    return response


def _explicit_currency(text: str) -> str | None:
    """Find an unambiguous currency, respecting explicit corrections."""
    matches = list(re.finditer(r"\b(?:USD|AED|INR|EUR|GBP|CAD|AUD)\b", text, re.I))
    if matches:
        accepted = [m.group().upper() for m in matches if not re.search(
            r"\b(?:not|no|isn't|isnt)\s*$", text[max(0, m.start() - 16):m.start()], re.I
        )]
        return accepted[-1] if accepted and len(set(accepted)) == 1 else None
    for symbol, code in (("US$", "USD"), ("C$", "CAD"), ("A$", "AUD"), ("₹", "INR"), ("€", "EUR"), ("£", "GBP")):
        if symbol.casefold() in text.casefold():
            return code
    return None


def _extract_explicit_budget(text: str) -> dict[str, str]:
    """Parse a clear numeric budget from common customer wording."""
    marker = re.search(r"\b(?:budget|price range|spend)\b", text, re.IGNORECASE)
    segment = text[marker.end() :] if marker else text
    segment = re.split(r"[;\n!?]|(?<!\d)\.(?!\d)", segment, maxsplit=1)[0]
    explicit_currency = _explicit_currency(segment)
    number = r"\d[\d,]*(?:\.\d+)?"
    unit = r"crores?|cr|lakhs?|lacs?|lac|l|millions?|mn|m|thousands?|k"
    range_match = re.search(
        rf"({number})\s*({unit})?\s*(?:-|to)\s*({number})\s*({unit})?\b",
        segment,
        re.IGNORECASE,
    )
    if range_match:
        low, high = Decimal(range_match.group(1).replace(",", "")), Decimal(
            range_match.group(3).replace(",", "")
        )
        suffix = (range_match.group(4) or range_match.group(2) or "").casefold()
        if not suffix and not (explicit_currency or "$" in segment):
            return {}
        multiplier = (
            Decimal(100_000)
            if suffix.startswith(("lakh", "lac")) or suffix == "l"
            else Decimal(10_000_000)
            if suffix.startswith(("crore", "cr"))
            else Decimal(1_000_000)
            if suffix.startswith(("million", "mn")) or suffix == "m"
            else Decimal(1_000) if suffix else Decimal(1)
        )
        result = {
            "budget_min": str(low * multiplier),
            "budget_max": str(high * multiplier),
        }
        if explicit_currency:
            result["currency"] = explicit_currency
        return result
    amount_match = re.search(rf"({number})\s*({unit})\b", segment, re.IGNORECASE)
    if amount_match:
        amount = Decimal(amount_match.group(1).replace(",", ""))
        suffix = amount_match.group(2).casefold()
        multiplier = (
            Decimal(100_000)
            if suffix.startswith(("lakh", "lac")) or suffix == "l"
            else Decimal(10_000_000)
            if suffix.startswith(("crore", "cr"))
            else Decimal(1_000_000)
            if suffix.startswith(("million", "mn")) or suffix == "m"
            else Decimal(1_000)
        )
        result = {"budget_max": str(amount * multiplier)}
        if explicit_currency:
            result["currency"] = explicit_currency
        return result
    # A plain number is safe only when the customer also gave an explicit currency.
    if explicit_currency or "$" in segment:
        amount_match = re.search(number, segment)
        if amount_match:
            amount = Decimal(amount_match.group().replace(",", ""))
            result = {"budget_max": str(amount)}
            if explicit_currency:
                result["currency"] = explicit_currency
            return result
    return {}


def _is_location_question(text: str) -> bool:
    return bool(re.match(
        r"^(?:what|which|where|how|can you|could you|would you|do you|are there)\b",
        text.strip().casefold(),
    ))


def _location_answer_parts(text: str) -> list[str]:
    """Parse simple location alternatives, omitting explicitly rejected clauses."""
    parts: list[str] = []
    for sentence in re.split(r"[.!?;]+", text):
        for part in re.split(r"\s+(?:or|and)\s+|,\s*", sentence, flags=re.I):
            part = part.strip(" ,.")
            if re.search(r"\b(?:out of (?:my |our )?budget|too expensive|cannot afford|can't afford|not interested|exclude|avoid)\b", part, re.I):
                continue
            part = re.sub(r"\s+(?:may\s*be|maybe|perhaps|will be good|would be good)$", "", part, flags=re.I).strip()
            if part:
                parts.append(part)
    return parts


_CANONICAL_PROPERTY_TYPES = (
    ("apartment", "apartment"),
    ("flat", "apartment"),
    ("villa", "villa"),
    ("townhouse", "townhouse"),
    ("penthouse", "penthouse"),
    ("duplex", "duplex"),
    ("plot", "plot"),
    ("land", "land"),
    ("office", "office"),
    ("retail", "retail"),
    ("warehouse", "warehouse"),
    ("godown", "warehouse"),
)


def _explicit_property_type(text: str) -> str | None:
    """Return a stated property type, never a question about property types."""
    normalized = text.strip().casefold()
    if not normalized or re.match(r"^(?:what|which|where|how|can|could|would|do|are)\b", normalized):
        return None
    for phrase, canonical in _CANONICAL_PROPERTY_TYPES:
        if re.search(rf"\b{re.escape(phrase)}\b", normalized):
            return canonical
    return None


def _explicit_bedroom_range(text: str) -> tuple[int, int] | None:
    """Extract a customer-stated bedroom configuration including bare `4-5`."""
    normalized = text.casefold().strip()
    match = re.search(
        r"\b(?P<low>\d{1,2})\s*(?:-|–|—|to)\s*(?P<high>\d{1,2})\s*(?:bhk|bed(?:room)?s?)?\b",
        normalized,
    )
    if match:
        low, high = int(match.group("low")), int(match.group("high"))
        return (low, high) if 0 <= low <= high <= 100 else None
    match = re.search(r"\b(?P<count>\d{1,2})\s*(?:bhk|bed(?:room)?s?)\b", normalized)
    if match:
        count = int(match.group("count"))
        return (count, count) if 0 <= count <= 100 else None
    return None


def _explicit_requirement_facts(text: str) -> list[tuple[str, Any]]:
    """Deterministic intake facts that are safe to take from the customer's words."""
    facts: list[tuple[str, Any]] = []
    property_type = _explicit_property_type(text)
    if property_type:
        facts.append(("property_type", property_type))
    bedrooms = _explicit_bedroom_range(text)
    if bedrooms:
        facts.extend((("bedrooms_min", bedrooms[0]), ("bedrooms_max", bedrooms[1])))
    if re.search(r"\b(?:car\s*park(?:ing)?|parking)\b", text, re.IGNORECASE):
        facts.append(("preferences", {"parking": "required"}))
    size = _extract_property_size(text)
    if size:
        facts.extend(size.items())
    return facts


def _extract_property_size(text: str) -> dict[str, Any]:
    amount = r"\d[\d,]*(?:\.\d+)?"
    match = re.search(
        rf"\b(?P<low>{amount})(?:\s*(?:-|–|—|to)\s*(?P<high>{amount}))?\s*"
        r"(?P<unit>sq\.?\s*ft\.?|square\s+(?:feet|foot)|sq\.?\s*m\.?|square\s+met(?:er|re)s?)\b",
        text, re.IGNORECASE,
    )
    if not match:
        return {}
    low = Decimal(match.group("low").replace(",", ""))
    high = Decimal((match.group("high") or match.group("low")).replace(",", ""))
    if low > high:
        return {}
    unit = re.sub(r"[.\s]", "", match.group("unit").casefold())
    result: dict[str, Any] = {"size_min": str(low), "size_max": str(high),
                              "size_unit": "sq m" if unit.startswith(("sqm", "squaremet")) else "sq ft"}
    area_type = re.search(r"\b(built[ -]?up|plot)\s+area\b", text, re.IGNORECASE)
    if area_type:
        result["preferences"] = {"size_area_type": "plot area" if area_type.group(1).casefold() == "plot" else "built-up area"}
    return result


def _transcript_requirement_facts(
    transcript: list[dict[str, str]], *, portfolio: bool = False
) -> list[tuple[str, str, Any, str | None, str]]:
    """Recover explicit answers tied to the agent's preceding intake question."""
    recovered: list[tuple[str, str, Any, str | None, str]] = []
    locations: list[str] = []
    turns = transcript[-40:]
    for index in range(1, len(turns)):
        question = turns[index - 1]
        answer = turns[index]
        if question.get("role") != "assistant" or answer.get("role") != "user":
            continue
        prompt = (question.get("text") or "").casefold()
        text = (answer.get("text") or "").strip()
        normalized = text.casefold().strip(" .,!?")
        if not text or normalized in {"hi", "hello", "hey", "okay sure", "ok sure"}:
            continue
        message_id = answer.get("message_id")
        entity_type = "portfolio_asset" if portfolio else "requirement"

        def add(field: str, value: Any, *, kind: str = entity_type) -> None:
            recovered.append((kind, field, value, message_id, text))

        if any(
            phrase in normalized
            for phrase in ("nothing right now", "nothing else", "i am done", "i'm done", "that's all", "no more questions")
        ):
            if portfolio:
                add("portfolio_notes", "No additional property details shared.")
            else:
                add("preferences", {"additional_preferences": "none"})
            continue

        if any(term in prompt for term in ("when would", "when do you", "timeline", "move in", "complete the purchase", "complete your purchase")):
            if portfolio:
                add("portfolio_notes", text)
            else:
                add("timing_text", text, kind="requirement")
            continue

        if any(term in prompt for term in ("budget", "price range", "how much", "investment amount")):
            budget = _extract_explicit_budget(text)
            if portfolio:
                amount = budget.get("value", budget.get("budget_max"))
                if amount is not None:
                    add("value", amount)
                currency = budget.get("value_currency", budget.get("currency"))
                if currency:
                    add("value_currency", currency)
            else:
                for field in ("budget_min", "budget_max", "currency"):
                    if field in budget:
                        add(field, budget[field])
                if "currency" not in budget and "$" not in text and (
                    "budget_min" in budget or "budget_max" in budget
                ):
                    inferred = _infer_location_currency(locations)
                    if inferred:
                        add("currency", inferred)
            continue

        if any(term in prompt for term in ("size", "square feet", "square foot", "acreage", "area range")):
            if not portfolio:
                size_facts = _extract_property_size(text)
                for field, value in size_facts.items():
                    add(field, value)
                if not size_facts and re.search(r"\b(?:flexible|no preference|any size)\b", text, re.I):
                    add("preferences", {"size_preference": "flexible"})
                continue
            size = re.search(
                r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>sq\.?\s*ft\.?|square\s+feet|square\s+foot|sq\.?\s*m|square\s+met(?:er|re)s?|acres?|hectares?)\b",
                text,
                re.IGNORECASE,
            )
            if size:
                amount = size.group("amount").replace(",", "")
                unit = size.group("unit").casefold()
                normalized_unit = (
                    "acre" if unit.startswith("acre") else
                    "ha" if unit.startswith("hectare") else
                    "sq m" if "square met" in unit or "sq m" in unit else "sq ft"
                )
                if portfolio:
                    add("size", amount)
                    add("size_unit", normalized_unit)
                else:
                    add("size_min", amount)
                    add("size_max", amount)
                    add("size_unit", normalized_unit)
            continue

        if any(term in prompt for term in (
            "area or neighbourhood", "area or neighborhood", "preferred area", "which area",
            "which neighborhood", "which neighbourhood", "which areas", "areas or communities",
            "neighborhoods or areas", "neighbourhoods or areas", "location",
        )) or re.search(r"\bwhich\b[^?]{0,40}\barea\b", prompt):
            if _is_location_question(text):
                continue
            if portfolio:
                add("location", text.removeprefix("For ").strip())
            else:
                location = text.removeprefix("For ").strip()
                location = re.sub(r"\s+(?:will|would) be (?:good|fine|great|suitable)[.!]*$", "", location, flags=re.I)
                parts = _location_answer_parts(location)
                if not parts:
                    continue
                locations.extend(parts)
                add("locations", parts)
            continue

        if any(term in prompt for term in ("own use", "investment, or another purpose", "primary objective", "what is the purpose", "own business use", "purpose for")):
            if portfolio:
                add("ownership_status", text)
            else:
                add("purpose", text, kind="requirement")
            continue

        if any(term in prompt for term in ("type of property", "type of commercial space", "what kind of property", "property type")):
            # A customer can ask what types exist while still giving a bedroom
            # count.  Save the count, but do not mistake the question itself for
            # their preferred type.
            property_type = _explicit_property_type(text)
            if property_type:
                add("property_type", property_type)
            bedrooms = _explicit_bedroom_range(text)
            if bedrooms and not portfolio:
                add("bedrooms_min", bedrooms[0])
                add("bedrooms_max", bedrooms[1])
            if not portfolio and re.search(r"\b(?:car\s*park(?:ing)?|parking)\b", text, re.IGNORECASE):
                add("preferences", {"parking": "required"})
            continue

        if any(term in prompt for term in ("amenit", "preference", "priorit", "what else would you like me to know")):
            if portfolio:
                add("portfolio_notes", text)
            elif not any(word in normalized for word in ("nothing", "none", "no preference")):
                add("preferences", {"practical_priorities": text})

    return recovered


def _transcript_transaction_type(transcript: list[dict[str, str]]) -> str | None:
    for turn in reversed(transcript[-40:]):
        if turn.get("role") != "user":
            continue
        text = (turn.get("text") or "").casefold()
        if re.search(r"\b(rent|rental|lease|leasing|tenant)\b", text):
            return "rent"
        if re.search(r"\b(sell|selling|sale|seller)\b", text):
            return "sell"
        if re.search(r"\b(buy|buying|purchase|purchasing|invest|investment)\b", text):
            return "buy"
    return None


def _infer_location_currency(locations: list[str]) -> str | None:
    normalized = " ".join(locations).casefold()
    india_markers = (
        "india", "goa", "mumbai", "delhi", "surat", "gandhinagar", "ahmedabad",
        "bengaluru", "bangalore", "chennai", "hyderabad", "pune", "kolkata",
        "jaipur", "lucknow", "noida", "gurugram", "gurgaon",
    )
    uae_markers = ("uae", "united arab emirates", "dubai", "abu dhabi", "sharjah", "ajman")
    if any(marker in normalized for marker in india_markers):
        return "INR"
    if any(marker in normalized for marker in uae_markers):
        return "AED"
    return None


def _is_contextual_reply(text: str, previous_assistant_message: str = "") -> bool:
    """Keep short answers linked to the assistant's most recent question."""
    normalized = text.casefold().strip()
    words = re.findall(r"[a-z0-9']+", normalized)
    if not words or "?" in normalized:
        return False
    if words[0] in {
        "what", "why", "how", "when", "where", "who", "can", "could", "would",
        "will", "is", "are", "do", "does", "did", "should",
    }:
        return False
    unsupported_markers = (
        "guarantee", "worth", "value", "price", "return", "forecast", "predict", "appreciation",
        "profit", "roi", "available", "availability", "recommend", "legal", "lawyer", "tax", "mortgage",
    )
    if any(marker in normalized for marker in unsupported_markers):
        return False
    return len(words) <= 4 or previous_assistant_message.rstrip().endswith("?")


def _is_unverified_claim_request(text: str) -> bool:
    normalized = text.casefold()
    markers = (
        "guarantee", "worth", "future value", "appreciation", "forecast", "predict",
        "roi", "return on investment", "investment return", "profit",
    )
    return any(marker in normalized for marker in markers)


def _is_property_options_question(text: str) -> bool:
    normalized = text.casefold()
    return bool(
        re.search(r"\bwhat\b.{0,60}\boptions?\b", normalized)
        or re.search(
            r"\bwhat\b.{0,60}\b(?:areas?|locations?)\b.{0,40}\bavailable\b",
            normalized,
        )
        or re.search(r"\bwhere\b.{0,30}\binvest\b", normalized)
        or re.search(r"\bnot sure where to invest\b", normalized)
    )


class ConversationWorker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        llm: LlmPort,
        settings: Settings,
        *,
        skill_directory: Path | None = None,
        worker_id: str | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.llm = llm
        self.settings = settings
        self.skill_directory = skill_directory or Path("skills")
        self.worker_id = worker_id or str(uuid.uuid4())

    def claim_one(self, now: datetime | None = None) -> uuid.UUID | None:
        now = now or datetime.now(UTC)
        with self.session_factory.begin() as session:
            events = list(
                session.scalars(
                    select(IntegrationEvent)
                    .where(
                        IntegrationEvent.integration == "app",
                        IntegrationEvent.event_type == "conversation.process_message",
                        IntegrationEvent.direction == "outbound",
                        or_(
                            IntegrationEvent.status.in_(("pending", "retry_wait")),
                            (IntegrationEvent.status == "processing")
                            & (IntegrationEvent.lease_expires_at <= now),
                        ),
                        or_(
                            IntegrationEvent.next_attempt_at.is_(None),
                            IntegrationEvent.next_attempt_at <= now,
                        ),
                    )
                    .order_by(IntegrationEvent.created_at, IntegrationEvent.id)
                    .limit(20)
                    .with_for_update(skip_locked=True)
                )
            )
            for event in events:
                if event.aggregate_id is not None:
                    earlier = session.scalar(
                        select(IntegrationEvent.id)
                        .where(
                            IntegrationEvent.integration == "app",
                            IntegrationEvent.event_type == event.event_type,
                            IntegrationEvent.aggregate_id == event.aggregate_id,
                            IntegrationEvent.id != event.id,
                            IntegrationEvent.created_at < event.created_at,
                            IntegrationEvent.status.in_(("pending", "processing", "retry_wait")),
                        )
                        .limit(1)
                    )
                    if earlier:
                        continue
                event.status = "processing"
                event.attempt_count += 1
                event.lease_owner = self.worker_id
                event.lease_expires_at = now + timedelta(seconds=90)
                logger.info(
                    "conversation_event_claimed event_id=%s attempt=%s worker_id=%s",
                    event.id,
                    event.attempt_count,
                    self.worker_id,
                )
                return event.id
        return None

    def process_one(self) -> bool:
        event_id = self.claim_one()
        if event_id is None:
            return False
        loaded_context = self._load_context(event_id)
        if loaded_context is None:
            logger.warning("conversation_context_unavailable event_id=%s", event_id)
            return True
        event, message, contact, conversation, transcript, known_context, known_fact_ids = (
            loaded_context
        )
        settings_mode = self.settings.ai_mode
        with self.session_factory() as session:
            control = session.get(RuntimeControl, 1)
            mode = control.ai_mode if control else settings_mode
            kill_switch = control.kill_switch if control else self.settings.ai_kill_switch
        logger.info(
            "conversation_processing_started event_id=%s message_id=%s conversation_id=%s "
            "mode=%s kill_switch=%s provider=%s",
            event_id,
            message.id,
            conversation.id,
            mode,
            kill_switch,
            "bedrock" if self.settings.bedrock_enabled else "fake",
        )
        if mode == "off":
            logger.info("conversation_processing_skipped event_id=%s reason=rollout_off", event_id)
            self._finish_without_model(event_id, "cancelled", "rollout_off")
            return True
        memory_summary = self._refresh_conversation_memory(conversation.id, transcript)
        if memory_summary:
            known_context = [
                item for item in known_context if item.get("kind") != "conversation_memory"
            ]
            known_context.append(
                {"kind": "conversation_memory", "summary": memory_summary}
            )
        try:
            skills = load_skills(self.skill_directory)
            inbound_text = (message.body_text or "").strip()
            skill = (
                skills["unknown"]
                if _is_unverified_claim_request(inbound_text)
                else select_skill(inbound_text, skills)
            )
            active_requirement_context = next(
                (
                    item
                    for item in known_context
                    if item.get("kind") == "active_property_requirement"
                ),
                None,
            )
            active_transaction = next(
                (
                    item.get("transaction_type")
                    for item in known_context
                    if item.get("kind") == "active_property_requirement"
                ),
                None,
            )
            previous_assistant_message = next(
                (
                    turn.get("text", "")
                    for turn in reversed(transcript[:-1])
                    if turn.get("role") == "assistant"
                ),
                "",
            )
            contextual_reply = _is_contextual_reply(
                inbound_text, previous_assistant_message
            )
            if skill.header.key != "unknown":
                if active_transaction in {"buy", "rent"}:
                    skill = skills["buyer"]
                elif active_transaction == "sell":
                    skill = skills["seller"]
            elif active_transaction in {"buy", "rent"} and not _is_unverified_claim_request(inbound_text):
                skill = skills["buyer"]
            elif active_transaction == "sell" and not _is_unverified_claim_request(inbound_text):
                skill = skills["seller"]
            elif contextual_reply:
                if active_transaction in {"buy", "rent"}:
                    skill = skills["buyer"]
                elif active_transaction == "sell":
                    skill = skills["seller"]
            if skill.header.key == "unknown" and (
                contextual_reply or _is_property_options_question(inbound_text)
            ) and not _is_unverified_claim_request(inbound_text):
                for turn in reversed(transcript[:-1]):
                    if turn.get("role") != "user":
                        continue
                    prior_skill = select_skill(turn.get("text", ""), skills)
                    if prior_skill.header.key != "unknown":
                        skill = prior_skill
                        break
            started_at = datetime.now(UTC)
            is_acknowledgement = inbound_text.casefold().strip("!.,? ") in {
                "yes",
                "yeah",
                "yep",
                "yup",
                "ok",
                "okay",
                "thanks",
                "thank you",
                "got it",
            }
            last_assistant_text = next(
                (
                    turn.get("text", "").casefold()
                    for turn in reversed(transcript[:-1])
                    if turn.get("role") == "assistant"
                ),
                "",
            )
            assistant_already_closed = any(
                phrase in last_assistant_text
                for phrase in (
                    "key details for your search",
                    "our team will connect with you shortly",
                    "thanks, i have the key details",
                )
            )
            from app.integrations.bedrock.provider import AssistantDecision

            if (
                (
                    active_requirement_context
                    and active_requirement_context.get("intake_complete")
                    or assistant_already_closed
                )
                and is_acknowledgement
            ):
                decision = AssistantDecision(
                    decision="answer",
                    response_text="Thanks! Please message us if you would like to discuss the next steps.",
                    intent=active_transaction
                    or {"buyer": "buy", "seller": "sell", "portfolio": "portfolio"}.get(
                        skill.header.intent, "general"
                    ),
                    confidence=0.95,
                )
            else:
                decision = self.llm.decide(
                    skill=skill,
                    inbound=message.body_text or "[message has no text; human review required]",
                    transcript=transcript,
                    context=known_context,
                )
            from app.integrations.bedrock.provider import AssistantDecision

            if isinstance(decision, AssistantDecision):
                expected_intents = {
                    "buyer": {"buy", "rent"},
                    "seller": {"sell"},
                }.get(skill.header.intent, set())
                if expected_intents:
                    user_texts = [
                        turn.get("text", "").casefold()
                        for turn in transcript
                        if turn.get("role") == "user"
                    ]
                    rent_context = active_transaction == "rent" or any(
                        is_rental_transaction_intent(text)
                        for text in [*user_texts, inbound_text.casefold()]
                    )
                    preferred_intent = (
                        "rent"
                        if skill.header.intent == "buyer" and rent_context
                        else active_transaction
                        if active_transaction in expected_intents
                        else "buy" if skill.header.intent == "buyer" else "sell"
                    )
                    if decision.intent != preferred_intent:
                        decision = decision.model_copy(update={"intent": preferred_intent})
                if (
                    skill.header.intent == "buyer"
                    and decision.decision == "answer"
                    and _is_property_options_question(inbound_text)
                ):
                    decision = decision.model_copy(
                        update={
                            "response_text": (
                                "I can’t verify live property availability or recommend where "
                                "to invest from this chat. I can help narrow the property search, "
                                "though. Would you like to start with apartments, villas, or "
                                "another property type?"
                            ),
                            "close_conversation": False,
                        }
                    )
                    logger.info(
                        "conversation_property_options_response_guarded event_id=%s",
                        event_id,
                    )
            elapsed_ms = int((datetime.now(UTC) - started_at).total_seconds() * 1000)
            logger.info(
                "conversation_model_completed event_id=%s skill=%s decision=%s "
                "confidence=%.3f latency_ms=%s",
                event_id,
                skill.header.key,
                decision.decision,
                decision.confidence,
                elapsed_ms,
            )
        except Exception:
            logger.exception(
                "conversation_processing_failed event_id=%s message_id=%s",
                event_id,
                message.id,
            )
            self._retry_or_dead_letter(event_id, "conversation_provider_error")
            return True
        self._persist_decision(
            event_id=event_id,
            message=message,
            contact=contact,
            conversation=conversation,
            transcript=transcript,
            known_context=known_context,
            known_fact_ids=known_fact_ids,
            skill_key=skill.header.key,
            decision=decision,
            mode=mode,
            kill_switch=kill_switch,
            elapsed_ms=elapsed_ms,
            interactive_payload=(
                {
                    "type": "list",
                    "body": (
                        "Hi, I’m Varun. I help with property enquiries. Are you looking to "
                        "buy, rent, invest, sell, or discuss a property you own?"
                    ),
                    "title": "Property enquiry",
                    "buttonLabel": "Choose an option",
                    "sections": [
                        {
                            "title": "I’m looking to…",
                            "rows": [
                                {"id": "buy", "title": "Buy"},
                                {"id": "rent", "title": "Rent"},
                                {"id": "invest", "title": "Invest"},
                                {"id": "sell", "title": "Sell"},
                                {"id": "own_property", "title": "Discuss my property"},
                            ],
                        }
                    ],
                }
                if self.settings.openwa_interactive_enabled
                and skill.header.key == "general"
                # The current inbound greeting is included as the last transcript item.
                # Only show the introductory menu when this is the first message in
                # the conversation; returning users should continue from their history.
                and len(transcript) == 1
                and (message.body_text or "").strip().casefold().strip("!.,? ")
                in {"hi", "hello", "hey", "hii", "hiii"}
                else None
            ),
        )
        return True

    def _load_context(
        self, event_id: uuid.UUID
    ) -> (
        tuple[
            IntegrationEvent,
            Message,
            Contact,
            Conversation,
            list[dict[str, str]],
            list[dict[str, str]],
            list[str],
        ]
        | None
    ):
        with self.session_factory.begin() as session:
            event = session.scalar(
                select(IntegrationEvent)
                .where(
                    IntegrationEvent.id == event_id, IntegrationEvent.lease_owner == self.worker_id
                )
                .with_for_update()
            )
            if event is None:
                logger.error("conversation_event_missing event_id=%s", event_id)
                return None
            try:
                message_id = uuid.UUID(str(event.payload_json["message_id"]))
            except (KeyError, TypeError, ValueError):
                event.status = "dead_letter"
                event.last_error_code = "invalid_message_reference"
                logger.error(
                    "conversation_event_failed event_id=%s reason=invalid_message_reference",
                    event_id,
                )
                return None
            message = session.get(Message, message_id)
            if message is None:
                event.status = "dead_letter"
                event.last_error_code = "inbound_message_missing"
                logger.error(
                    "conversation_event_failed event_id=%s reason=inbound_message_missing",
                    event_id,
                )
                return None
            conversation = session.scalar(
                select(Conversation)
                .where(Conversation.id == message.conversation_id)
                .with_for_update()
            )
            if conversation is None:
                event.status = "dead_letter"
                event.last_error_code = "conversation_missing"
                logger.error(
                    "conversation_event_failed event_id=%s reason=conversation_missing", event_id
                )
                return None
            contact = session.get(Contact, conversation.contact_id)
            if contact is None:
                event.status = "dead_letter"
                event.last_error_code = "contact_missing"
                logger.error(
                    "conversation_event_failed event_id=%s reason=contact_missing", event_id
                )
                return None
            if contact.consent_status == "opted_out" or conversation.state != "active_agent":
                event.status = "cancelled"
                event.last_error_code = (
                    "contact_opted_out"
                    if contact.consent_status == "opted_out"
                    else "conversation_not_agent_owned"
                )
                event.processed_at = datetime.now(UTC)
                event.lease_owner = None
                event.lease_expires_at = None
                logger.info(
                    "conversation_processing_cancelled event_id=%s conversation_id=%s reason=%s",
                    event_id,
                    conversation.id,
                    event.last_error_code,
                )
                return None
            messages = list(
                session.scalars(
                    select(Message)
                    .where(Message.conversation_id == conversation.id)
                    .order_by(Message.created_at.desc(), Message.id.desc())
                    .limit(40)
                )
            )
            messages.reverse()
            transcript = [
                {
                    "role": "assistant" if item.direction == "outbound" else "user",
                    "text": item.body_text or f"[{item.message_type} message]",
                    "message_id": str(item.id),
                }
                for item in messages
            ]
            facts = list(
                session.scalars(
                    select(ContextFact)
                    .where(
                        ContextFact.contact_id == contact.id, ContextFact.superseded_at.is_(None)
                    )
                    .order_by(ContextFact.created_at.desc())
                    .limit(50)
                )
            )
            known_fact_ids = [str(fact.id) for fact in facts]
            known_context = [
                {
                    "kind": "accepted_context_fact",
                    "entity_type": fact.entity_type,
                    "field_key": fact.field_key,
                    "value_json": json.dumps(fact.value_json, ensure_ascii=False),
                    "confidence": (
                        str(fact.confidence) if fact.confidence is not None else "admin_verified"
                    ),
                }
                for fact in facts
            ]
            if contact.display_name:
                known_context.append({"kind": "contact", "display_name": contact.display_name})
            active_requirement = session.scalar(
                select(PropertyRequirement)
                .where(
                    PropertyRequirement.contact_id == contact.id,
                    PropertyRequirement.status == "active",
                    exists().where(
                        ContextFact.entity_type == "requirement",
                        ContextFact.entity_id == PropertyRequirement.id,
                        ContextFact.superseded_at.is_(None),
                    ),
                )
                .order_by(PropertyRequirement.updated_at.desc())
                .limit(1)
            )
            if active_requirement is not None:
                requirement_context = {
                    "kind": "active_property_requirement",
                    "transaction_type": active_requirement.transaction_type,
                    "purpose": active_requirement.purpose,
                    "locations": active_requirement.locations,
                    "property_type": active_requirement.property_type,
                    "budget_min": (
                        str(active_requirement.budget_min)
                        if active_requirement.budget_min is not None
                        else None
                    ),
                    "budget_max": (
                        str(active_requirement.budget_max)
                        if active_requirement.budget_max is not None
                        else None
                    ),
                    "currency": active_requirement.currency,
                    "bedrooms_min": active_requirement.bedrooms_min,
                    "bedrooms_max": active_requirement.bedrooms_max,
                    "timing_text": active_requirement.timing_text,
                    "preferences": active_requirement.preferences,
                    "notes": active_requirement.notes,
                    "match_readiness": active_requirement.match_readiness,
                }
                missing_core = _requirement_missing_core_fields(active_requirement)
                requirement_context["missing_core_fields"] = missing_core
                requirement_context["intake_complete"] = not missing_core
                known_context.append(requirement_context)
            client_context = session.scalar(
                select(ClientContext).where(ClientContext.contact_id == contact.id)
            )
            if client_context is not None:
                if client_context.purpose_notes:
                    known_context.append(
                        {"kind": "client_context", "purpose_notes": client_context.purpose_notes}
                    )
                if client_context.other_shared_context:
                    known_context.append(
                        {
                            "kind": "customer_shared_context",
                            "value_json": json.dumps(
                                client_context.other_shared_context, ensure_ascii=False
                            ),
                        }
                    )
            private_notes = list(
                session.scalars(
                    select(AdminContextNote)
                    .where(
                        AdminContextNote.conversation_id == conversation.id,
                        AdminContextNote.superseded_at.is_(None),
                    )
                    .order_by(AdminContextNote.created_at.desc())
                    .limit(10)
                )
            )
            known_context.extend(
                {"kind": "private_admin_note", "text": note.note_text} for note in private_notes
            )
            memory = session.get(ConversationMemory, conversation.id)
            if memory is not None and memory.summary.strip():
                known_context.append(
                    {"kind": "conversation_memory", "summary": memory.summary}
                )
            session.add(
                AuditEvent(
                    actor_type="system",
                    actor_id=self.worker_id,
                    action="conversation.model_context_read",
                    entity_type="conversation",
                    entity_id=str(conversation.id),
                    after_json={
                        "message_count": len(messages),
                        "fact_count": len(facts),
                        "private_note_count": len(private_notes),
                    },
                )
            )
            # Keep detached records usable after this read transaction closes.
            session.expunge(event)
            session.expunge(message)
            session.expunge(contact)
            session.expunge(conversation)
            return (
                event,
                message,
                contact,
                conversation,
                transcript,
                known_context,
                known_fact_ids,
            )

    def _refresh_conversation_memory(
        self, conversation_id: uuid.UUID, recent_transcript: list[dict[str, str]]
    ) -> str | None:
        summarize = getattr(self.llm, "summarize_memory", None)
        if not callable(summarize) or not recent_transcript:
            return None
        try:
            cutoff_id = uuid.UUID(str(recent_transcript[0]["message_id"]))
        except (KeyError, TypeError, ValueError):
            logger.warning(
                "conversation_memory_refresh_skipped conversation_id=%s reason=missing_cutoff",
                conversation_id,
            )
            return None

        for _ in range(_MEMORY_BATCHES_PER_EVENT):
            with self.session_factory() as session:
                conversation = session.get(Conversation, conversation_id)
                cutoff = session.get(Message, cutoff_id)
                if conversation is None or cutoff is None:
                    return None
                conversation_version = conversation.version
                memory = session.get(ConversationMemory, conversation_id)
                prior_summary = memory.summary if memory is not None else ""
                cursor_at = memory.summarized_through_at if memory is not None else None
                cursor_id = (
                    memory.summarized_through_message_id if memory is not None else None
                )
                pending_conditions = [
                    Message.conversation_id == conversation_id,
                    or_(
                        Message.created_at < cutoff.created_at,
                        (Message.created_at == cutoff.created_at) & (Message.id < cutoff.id),
                    ),
                ]
                if cursor_at is not None:
                    pending_conditions.append(
                        or_(
                            Message.created_at > cursor_at,
                            (Message.created_at == cursor_at)
                            & (Message.id > cursor_id),
                        )
                    )
                pending = list(
                    session.scalars(
                        select(Message)
                        .where(*pending_conditions)
                        .order_by(Message.created_at, Message.id)
                        .limit(_MEMORY_BATCH_MAX_MESSAGES)
                    )
                )
                batch: list[dict[str, str]] = []
                batch_characters = 0
                for item in pending:
                    text = item.body_text or f"[{item.message_type} message]"
                    if batch and batch_characters + len(text) > _MEMORY_BATCH_MAX_CHARACTERS:
                        break
                    batch.append(
                        {
                            "role": "assistant" if item.direction == "outbound" else "user",
                            "text": text,
                            "message_id": str(item.id),
                        }
                    )
                    batch_characters += len(text)
                    if batch_characters >= _MEMORY_BATCH_MAX_CHARACTERS:
                        break
                if not batch:
                    return prior_summary or None
                last_batch_message_id = uuid.UUID(batch[-1]["message_id"])
                last_batch_message_at = session.get(
                    Message, last_batch_message_id
                ).created_at

            try:
                next_summary = summarize(prior_summary, batch)
            except Exception:
                logger.exception(
                    "conversation_memory_summary_failed conversation_id=%s "
                    "batch_messages=%s",
                    conversation_id,
                    len(batch),
                )
                return prior_summary or None
            if not isinstance(next_summary, str) or not next_summary.strip():
                logger.warning(
                    "conversation_memory_summary_empty conversation_id=%s",
                    conversation_id,
                )
                return prior_summary or None
            next_summary = next_summary.strip()[-_MEMORY_SUMMARY_MAX_CHARACTERS:]

            with self.session_factory.begin() as session:
                current_conversation = session.scalar(
                    select(Conversation)
                    .where(Conversation.id == conversation_id)
                    .with_for_update()
                )
                if (
                    current_conversation is None
                    or current_conversation.version != conversation_version
                ):
                    logger.info(
                        "conversation_memory_summary_discarded conversation_id=%s "
                        "reason=conversation_changed",
                        conversation_id,
                    )
                    return None
                memory = session.scalar(
                    select(ConversationMemory)
                    .where(ConversationMemory.conversation_id == conversation_id)
                    .with_for_update()
                )
                current_cursor = (
                    (memory.summarized_through_at, memory.summarized_through_message_id)
                    if memory is not None
                    else (None, None)
                )
                if current_cursor != (cursor_at, cursor_id):
                    logger.info(
                        "conversation_memory_summary_discarded conversation_id=%s "
                        "reason=cursor_advanced",
                        conversation_id,
                    )
                    return memory.summary if memory and memory.summary.strip() else None
                if memory is None:
                    memory = ConversationMemory(conversation_id=conversation_id)
                    session.add(memory)
                memory.summary = next_summary
                memory.summarized_through_at = last_batch_message_at
                memory.summarized_through_message_id = last_batch_message_id
                logger.info(
                    "conversation_memory_summary_updated conversation_id=%s "
                    "batch_messages=%s summary_characters=%s through_message_id=%s",
                    conversation_id,
                    len(batch),
                    len(next_summary),
                    last_batch_message_id,
                )
        return next_summary

    def _persist_decision(
        self,
        *,
        event_id: uuid.UUID,
        message: Message,
        contact: Contact,
        conversation: Conversation,
        transcript: list[dict[str, str]],
        known_context: list[dict[str, str]],
        known_fact_ids: list[str],
        skill_key: str,
        decision: object,
        mode: str,
        kill_switch: bool,
        elapsed_ms: int,
        interactive_payload: dict[str, Any] | None = None,
    ) -> None:
        from app.integrations.bedrock.provider import AssistantDecision

        if not isinstance(decision, AssistantDecision):
            logger.error("conversation_decision_invalid event_id=%s", event_id)
            self._retry_or_dead_letter(event_id, "invalid_decision_type")
            return
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            event = session.scalar(
                select(IntegrationEvent).where(IntegrationEvent.id == event_id).with_for_update()
            )
            locked_conversation = session.scalar(
                select(Conversation).where(Conversation.id == conversation.id).with_for_update()
            )
            locked_contact = session.scalar(
                select(Contact).where(Contact.id == contact.id).with_for_update()
            )
            if event is None or locked_conversation is None or locked_contact is None:
                logger.error(
                    "conversation_decision_not_persisted event_id=%s reason=record_missing",
                    event_id,
                )
                return
            if event.status != "processing" or event.lease_owner != self.worker_id:
                logger.warning(
                    "conversation_decision_not_persisted event_id=%s reason=lease_lost status=%s",
                    event_id,
                    event.status,
                )
                return
            candidate_name = (decision.customer_name or "").strip()
            source_message_id = decision.customer_name_source_message_id
            source_quote = decision.customer_name_original_text
            source_turn = next(
                (
                    turn
                    for turn in transcript
                    if turn.get("role") == "user"
                    and turn.get("message_id") == source_message_id
                ),
                None,
            )
            source_text = source_turn.get("text", "") if source_turn else ""
            evidence_valid = bool(
                candidate_name
                and source_quote
                and source_quote in source_text
                and candidate_name.casefold() in source_quote.casefold()
            )
            existing_name = locked_contact.display_name or ""
            cleaned_existing_name = clean_stored_customer_name(existing_name)
            existing_is_placeholder = (
                " ".join(existing_name.casefold().split()) == "whatsapp contact"
            )
            if evidence_valid and (
                not existing_name
                or existing_is_placeholder
                or cleaned_existing_name != existing_name
            ):
                locked_contact.display_name = candidate_name
                logger.info(
                    "conversation_customer_name_saved contact_id=%s source_message_id=%s",
                    locked_contact.id,
                    source_message_id,
                )
            if decision.intent in {"buy", "rent", "sell", "portfolio", "general", "mixed"}:
                locked_conversation.active_intent = decision.intent
            active_handover = session.scalar(
                select(HandoverCase.id).where(
                    HandoverCase.conversation_id == locked_conversation.id,
                    HandoverCase.status.in_(("open", "assigned", "admin_owned")),
                )
            )
            if (
                locked_conversation.state != "active_agent"
                or locked_contact.consent_status == "opted_out"
                or active_handover is not None
            ):
                event.status = "cancelled"
                event.last_error_code = (
                    "contact_opted_out"
                    if locked_contact.consent_status == "opted_out"
                    else "conversation_human_owned"
                )
                event.processed_at = now
                event.lease_owner = None
                event.lease_expires_at = None
                logger.info(
                    "conversation_decision_cancelled event_id=%s conversation_id=%s reason=%s",
                    event_id,
                    locked_conversation.id,
                    event.last_error_code,
                )
                return
            facts_digest = hashlib.sha256(
                json.dumps(
                    {"transcript": transcript, "known_context": known_context}, sort_keys=True
                ).encode()
            ).hexdigest()
            run = AgentRun(
                conversation_id=locked_conversation.id,
                trigger_message_id=message.id,
                application_release=self.settings.app_release,
                model_provider="bedrock" if self.settings.bedrock_enabled else "fake",
                model_name=self.settings.bedrock_model_id or "deterministic-fake",
                rollout_mode=mode,
                known_fact_ids_json=known_fact_ids,
                requested_field_keys_json=[],
                decision_context_hash=facts_digest,
                latency_ms=elapsed_ms,
            )
            session.add(run)
            session.flush()
            message.sentiment = decision.sentiment
            message.sentiment_confidence = Decimal(str(decision.sentiment_confidence))
            fact_conflict = self._apply_proposed_facts(
                session,
                locked_contact,
                locked_conversation,
                message,
                decision,
                now,
                skill_key=skill_key,
                transcript=transcript,
            )
            active_requirement = session.scalar(
                select(PropertyRequirement)
                .where(
                    PropertyRequirement.contact_id == locked_contact.id,
                    PropertyRequirement.status == "active",
                    exists().where(
                        ContextFact.entity_type == "requirement",
                        ContextFact.entity_id == PropertyRequirement.id,
                        ContextFact.superseded_at.is_(None),
                    ),
                )
                .order_by(PropertyRequirement.updated_at.desc())
                .limit(1)
                .with_for_update()
            )
            missing_core_fields = (
                _requirement_missing_core_fields(active_requirement)
                if active_requirement is not None
                else []
            )
            if active_requirement is not None and active_requirement.match_readiness != "needs_review":
                active_requirement.match_readiness = (
                    "ready" if not missing_core_fields else "incomplete"
                )
                logger.info(
                    "conversation_requirement_readiness_updated requirement_id=%s status=%s "
                    "missing_fields=%s",
                    active_requirement.id,
                    active_requirement.match_readiness,
                    missing_core_fields,
                )
            if (
                decision.decision == "handover"
                or locked_contact.consent_status == "opted_out"
                or fact_conflict
            ):
                case = session.scalar(
                    select(HandoverCase)
                    .where(
                        HandoverCase.conversation_id == locked_conversation.id,
                        HandoverCase.status.in_(("open", "assigned", "admin_owned")),
                    )
                    .with_for_update()
                )
                if case is None:
                    if locked_contact.consent_status == "opted_out":
                        handover_reason_code, handover_reason_summary = "opt_out", None
                    elif fact_conflict:
                        handover_reason_code, handover_reason_summary = "context_conflict", None
                    else:
                        handover_reason_code, handover_reason_summary = _handover_reason_fields(
                            decision.handover_reason or "low_confidence"
                        )
                    case = HandoverCase(
                        conversation_id=locked_conversation.id,
                        reason_code=handover_reason_code,
                        reason_summary=handover_reason_summary,
                        trigger_message_id=message.id,
                        status="open",
                    )
                    session.add(case)
                locked_conversation.state = "admin_owned"
                locked_conversation.version += 1
                run.status = "handed_over"
                run.decision_type = "handover"
                run.handover_reason = case.reason_code
                ack_allowed = (
                    locked_contact.consent_status != "opted_out"
                    and not kill_switch
                    and mode in {"active", "canary"}
                )
                if ack_allowed and mode == "canary":
                    allowlisted = session.scalar(
                        select(AiRolloutAllowlist.id).where(
                            AiRolloutAllowlist.contact_id == locked_contact.id,
                            or_(
                                AiRolloutAllowlist.expires_at.is_(None),
                                AiRolloutAllowlist.expires_at > now,
                            ),
                        )
                    )
                    ack_allowed = allowlisted is not None
                if ack_allowed:
                    acknowledgement, _ = enqueue_outbound_message(
                        session,
                        conversation_id=locked_conversation.id,
                        sender_type="automated_agent",
                        agent_run_id=run.id,
                        body_text="I’ll ask a team member to check this and get back to you.",
                        idempotency_key=f"agent-handover-ack:{run.id}",
                    )
                    acknowledgement.message_type = "handover_ack"
                    run.response_message_id = acknowledgement.id
                    logger.info(
                        "conversation_handover_ack_queued event_id=%s run_id=%s message_id=%s",
                        event_id,
                        run.id,
                        acknowledgement.id,
                    )
                logger.info(
                    "conversation_handover_created event_id=%s run_id=%s conversation_id=%s "
                    "reason=%s confidence=%.3f",
                    event_id,
                    run.id,
                    locked_conversation.id,
                    case.reason_code,
                    decision.confidence,
                )
            else:
                response_text = decision.response_text
                close_requested = bool(decision.close_conversation)
                if skill_key == "seller" and active_requirement is not None and decision.decision == "answer":
                    previous_question = next(
                        (turn.get("text", "") for turn in reversed(transcript[:-1])
                         if turn.get("role") == "assistant"),
                        "",
                    )
                    seller_result = _seller_closing_response(
                        message.body_text or "", previous_question, missing_core_fields
                    )
                    if seller_result is not None:
                        response_text, close_requested = seller_result
                if skill_key == "buyer" and decision.decision == "answer":
                    response_text = _buyer_targeted_followup(
                        response_text, message.body_text or "", missing_core_fields,
                        close=close_requested,
                    )
                    customer_text = message.body_text or ""
                    if "$" in customer_text and _explicit_currency(customer_text) is None and _extract_explicit_budget(customer_text):
                        response_text = "Thanks, I’ve noted the amount. Is that in US dollars, or another dollar currency?"
                        close_requested = False
                    elif _explicit_currency(customer_text) and response_text:
                        stated_currency = _explicit_currency(customer_text)
                        mentioned = re.findall(r"\b(?:USD|AED|INR|EUR|GBP|CAD|AUD)\b", response_text, re.I)
                        if any(code.upper() != stated_currency for code in mentioned):
                            response_text = f"Thanks, I’ve noted the budget currency as {stated_currency}. What would you like to share next?"
                            close_requested = False
                    if (close_requested and response_text and re.search(
                        r"\b(?:will|i['’]ll|we['’]ll)\s+"
                        r"(?:get back|follow up|contact|call|reach out)",
                        response_text, re.I,
                    )):
                        response_text = (
                            "Thanks, I’ve recorded the details you shared. "
                            "If you’d like to discuss next steps with a team member, please let me know."
                        )
                eligible = mode in {"active", "canary"}
                if mode == "canary":
                    allow = session.scalar(
                        select(AiRolloutAllowlist.id).where(
                            AiRolloutAllowlist.contact_id == locked_contact.id,
                            or_(
                                AiRolloutAllowlist.expires_at.is_(None),
                                AiRolloutAllowlist.expires_at > now,
                            ),
                        )
                    )
                    eligible = allow is not None
                if eligible and locked_conversation.state == "active_agent":
                    close_after_send = bool(
                        close_requested
                        and decision.decision == "answer"
                        and locked_contact.consent_status != "opted_out"
                        and not fact_conflict
                    )
                    response, _ = enqueue_outbound_message(
                        session,
                        conversation_id=locked_conversation.id,
                        sender_type="automated_agent",
                        agent_run_id=run.id,
                        body_text=(
                            "Hi, I’m Varun. I help with property enquiries. Are you looking to "
                            "buy, rent, invest, sell, or discuss a property you own?"
                            if interactive_payload
                            else response_text
                        ),
                        idempotency_key=f"agent:{run.id}",
                        skill_key=skill_key,
                        application_release=self.settings.app_release,
                        interactive_payload=interactive_payload,
                        close_conversation_on_accept=close_after_send,
                    )
                    run.response_message_id = response.id
                    run.status = "completed"
                    run.decision_type = "answer"
                    logger.info(
                        "conversation_reply_enqueued event_id=%s run_id=%s message_id=%s "
                        "conversation_id=%s mode=%s close_after_send=%s",
                        event_id,
                        run.id,
                        response.id,
                        locked_conversation.id,
                        mode,
                        close_after_send,
                    )
                    if interactive_payload is not None:
                        logger.info(
                            "conversation_property_menu_queued event_id=%s message_id=%s",
                            event_id,
                            response.id,
                        )
                else:
                    session.add(
                        AgentRunDraft(
                            agent_run_id=run.id,
                            draft_text=response_text
                            or "This message needs a human review.",
                            status="pending_admin",
                            expires_at=now + timedelta(hours=24),
                        )
                    )
                    run.status = "completed"
                    run.decision_type = "draft"
                    draft_reason = (
                        "shadow_mode"
                        if mode not in {"active", "canary"}
                        else "canary_not_allowlisted"
                    )
                    logger.info(
                        "conversation_reply_saved_as_draft event_id=%s run_id=%s "
                        "conversation_id=%s mode=%s reason=%s",
                        event_id,
                        run.id,
                        locked_conversation.id,
                        mode,
                        draft_reason,
                    )
            run.skill_key = skill_key
            run.completed_at = now
            event.status = "succeeded"
            event.processed_at = now
            event.lease_owner = None
            event.lease_expires_at = None

    @staticmethod
    def _apply_proposed_facts(
        session: Session,
        contact: Contact,
        conversation: Conversation,
        message: Message,
        decision: object,
        now: datetime,
        *,
        skill_key: str,
        transcript: list[dict[str, str]] | None = None,
    ) -> bool:
        from app.integrations.bedrock.provider import AssistantDecision

        if not isinstance(decision, AssistantDecision):
            return False
        explicit_budget = _extract_explicit_budget(message.body_text or "")
        raw_currency = _explicit_currency(message.body_text or "")
        if raw_currency and re.search(r"\b(?:not|instead|currency|rather|correct|correction)\b", message.body_text or "", re.I):
            explicit_budget["currency"] = raw_currency
        ambiguous_dollar = "$" in (message.body_text or "") and raw_currency is None
        explicit_requirement_facts = _explicit_requirement_facts(message.body_text or "")
        proposed_facts = list(decision.proposed_facts)
        if ambiguous_dollar:
            proposed_facts = [fact for fact in proposed_facts if not (
                fact.entity_type == "requirement" and fact.field_key == "currency"
            )]
        if explicit_budget:
            # Prefer the direct amount parsed from the customer's own wording
            # over a less precise model extraction for this same message.
            proposed_facts = [
                fact
                for fact in proposed_facts
                if not (
                    fact.entity_type == "requirement"
                    and fact.field_key in explicit_budget
                )
            ]
            proposed_facts.extend(
                ProposedFact(
                    entity_type="requirement",
                    field_key=field_key,
                    value=value,
                    original_text=message.body_text or "",
                    confidence=0.99,
                )
                for field_key, value in explicit_budget.items()
            )
        if explicit_requirement_facts:
            explicit_fields = {
                field_key
                for field_key, _ in explicit_requirement_facts
                if field_key != "preferences"
            }
            # Customer wording is more reliable than a model guess for these
            # closed intake fields (especially short answers such as "4-5").
            proposed_facts = [
                fact
                for fact in proposed_facts
                if not (
                    fact.entity_type == "requirement"
                    and fact.field_key in explicit_fields
                )
            ]
            proposed_facts.extend(
                ProposedFact(
                    entity_type="requirement",
                    field_key=field_key,
                    value=value,
                    original_text=message.body_text or "",
                    confidence=0.99,
                )
                for field_key, value in explicit_requirement_facts
            )
        proposed_with_sources: list[tuple[ProposedFact, uuid.UUID]] = [
            (fact, message.id) for fact in proposed_facts
        ]
        recovered_facts = _transcript_requirement_facts(
            transcript or [],
            portfolio=(skill_key == "portfolio" or decision.intent == "portfolio"),
        )
        for entity_type, field_key, value, source_message_id, original_text in recovered_facts:
            try:
                proposed = ProposedFact(
                    entity_type=entity_type,
                    field_key=field_key,
                    value=value,
                    original_text=original_text,
                    confidence=0.99,
                )
                proposed_with_sources.append(
                    (
                        proposed,
                        uuid.UUID(source_message_id) if source_message_id else message.id,
                    )
                )
            except (ValueError, TypeError):
                logger.info(
                    "conversation_transcript_fact_skipped field=%s reason=invalid_extracted_value",
                    field_key,
                )
        # Keep replayed location answers in transcript order. The source-message
        # guard below protects every field from stale replayed answers.
        transcript_order = {
            turn.get("message_id"): index for index, turn in enumerate(transcript or [])
            if turn.get("message_id")
        }
        location_facts = [item for item in proposed_with_sources if item[0].field_key == "locations"]
        proposed_with_sources = [item for item in proposed_with_sources if item[0].field_key != "locations"]
        location_facts.sort(key=lambda item: transcript_order.get(str(item[1]), len(transcript_order)))
        proposed_with_sources.extend(location_facts)
        if recovered_facts:
            logger.info(
                "conversation_transcript_facts_recovered conversation_id=%s count=%s "
                "fields=%s",
                conversation.id,
                len(recovered_facts),
                sorted({fact[1] for fact in recovered_facts}),
            )
        active_transaction = session.scalar(
            select(PropertyRequirement.transaction_type)
            .where(
                PropertyRequirement.contact_id == contact.id,
                PropertyRequirement.status == "active",
                exists().where(
                    ContextFact.entity_type == "requirement",
                    ContextFact.entity_id == PropertyRequirement.id,
                    ContextFact.superseded_at.is_(None),
                ),
            )
            .order_by(PropertyRequirement.updated_at.desc())
            .limit(1)
        )
        requirement: PropertyRequirement | None = None
        asset: PortfolioAsset | None = None
        # Investment acquisitions are buy requirements; portfolio_asset facts still
        # follow the separate existing-asset path below.
        intent_map = {"buy": "buy", "rent": "rent", "sell": "sell", "portfolio": "buy"}
        allowed_fields = {
            "requirement": {
                "property_type",
                "locations",
                "budget_min",
                "budget_max",
                "currency",
                "bedrooms_min",
                "bedrooms_max",
                "size_min",
                "size_max",
                "size_unit",
                "timing_text",
                "purpose",
                "preferences",
                "notes",
            },
            "portfolio_asset": {
                "property_type",
                "location",
                "ownership_status",
                "bedrooms",
                "size",
                "size_unit",
                "value",
                "value_currency",
                "portfolio_notes",
            },
        }
        string_field_limits = {
            "property_type": 64,
            "ownership_status": 64,
            "purpose": 128,
            "size_unit": 24,
            "timing_text": 512,
        }
        conflict = False
        persisted_fact_count = 0
        pending_facts: dict[tuple[str, uuid.UUID, str], ContextFact] = {}
        logger.info(
            "conversation_structured_facts_received conversation_id=%s message_id=%s count=%s",
            conversation.id,
            message.id,
            len(proposed_facts),
        )
        for proposed, source_message_id in proposed_with_sources:
            if (
                proposed.field_key not in allowed_fields[proposed.entity_type]
            ):
                continue
            if proposed.field_key in {"locations", "location"}:
                source_message = session.get(Message, source_message_id)
                if source_message is not None and _is_location_question(source_message.body_text or ""):
                    continue
            projection: Any
            if proposed.entity_type == "requirement":
                transaction = (
                    intent_map.get(decision.intent)
                    or active_transaction
                )
                if transaction is None:
                    continue
                if requirement is None:
                    requirement = session.scalar(
                        select(PropertyRequirement)
                        .where(
                            PropertyRequirement.contact_id == contact.id,
                            PropertyRequirement.transaction_type == transaction,
                            PropertyRequirement.status == "active",
                            exists().where(
                                ContextFact.entity_type == "requirement",
                                ContextFact.entity_id == PropertyRequirement.id,
                                ContextFact.superseded_at.is_(None),
                            ),
                        )
                        .order_by(PropertyRequirement.updated_at.desc())
                        .limit(1)
                        .with_for_update()
                    )
                    if requirement is None:
                        requirement = PropertyRequirement(
                            contact_id=contact.id,
                            conversation_id=conversation.id,
                            transaction_type=transaction,
                            locations=[],
                            preferences={},
                            status="active",
                            match_readiness="incomplete",
                        )
                        session.add(requirement)
                        session.flush()
                        session.add(
                            ContextFact(
                                contact_id=contact.id,
                                entity_type="requirement",
                                entity_id=requirement.id,
                                field_key="transaction_type",
                                value_json={
                                    "value": transaction,
                                    "original_text": message.body_text or "",
                                },
                                confidence=Decimal(str(decision.confidence)),
                                source_type="agent_extraction",
                                source_message_id=message.id,
                                valid_from=now,
                            )
                        )
                entity_type, entity_id, projection = "requirement", requirement.id, requirement
            else:
                if asset is None:
                    asset = PortfolioAsset(contact_id=contact.id, status="unknown")
                    session.add(asset)
                    session.flush()
                entity_type, entity_id, projection = "portfolio_asset", asset.id, asset
            field_key = proposed.field_key
            value = proposed.value
            if field_key == "locations" and isinstance(value, list):
                value = [
                    (
                        {"label": item, "source_text": proposed.original_text}
                        if isinstance(item, str)
                        else item
                    )
                    for item in value
                ]
            if field_key in {"budget_min", "budget_max", "size_min", "size_max", "size", "value"}:
                try:
                    value = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    continue
                if value < 0:
                    continue
            if field_key in {"bedrooms_min", "bedrooms_max", "bedrooms"}:
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
                    logger.warning(
                        "conversation_bedroom_fact_rejected reason=invalid_numeric_value "
                        "field=%s value=%r source_message_id=%s",
                        field_key,
                        value,
                        source_message_id,
                    )
                    continue
            if field_key in {"currency", "value_currency"}:
                if not isinstance(value, str) or len(value) != 3 or not value.isalpha():
                    continue
                value = value.upper()
            if field_key in {
                "property_type",
                "size_unit",
                "timing_text",
                "purpose",
                "notes",
                "ownership_status",
                "portfolio_notes",
            } and not isinstance(value, str):
                continue
            if field_key in string_field_limits:
                value = value.strip()
                if not value or len(value) > string_field_limits[field_key]:
                    logger.warning(
                        "conversation_fact_rejected_invalid_length field_key=%s length=%s max=%s",
                        field_key,
                        len(value),
                        string_field_limits[field_key],
                    )
                    continue
            if field_key == "locations" and isinstance(value, str):
                value = [{"label": value, "source_text": proposed.original_text}]
            if field_key == "locations" and not isinstance(value, list):
                continue
            if field_key == "location" and isinstance(value, str):
                value = {"label": value, "source_text": proposed.original_text}
            if field_key == "location" and not isinstance(value, dict):
                continue
            if field_key == "preferences" and not isinstance(value, dict):
                continue
            if field_key == "preferences":
                value = {**(projection.preferences or {}), **value}
            if field_key in {"budget_min", "budget_max", "size_min", "size_max"}:
                other_field = {
                    "budget_min": "budget_max",
                    "budget_max": "budget_min",
                    "size_min": "size_max",
                    "size_max": "size_min",
                }[field_key]
                other = getattr(projection, other_field)
                invalid_range = other is not None and (
                    (field_key.endswith("_min") and value > other)
                    or (field_key.endswith("_max") and value < other)
                )
                if invalid_range:
                    conflict = True
                    continue
            if field_key in {"bedrooms_min", "bedrooms_max"}:
                other_field = "bedrooms_max" if field_key == "bedrooms_min" else "bedrooms_min"
                proposed_other = next(
                    (
                        candidate.value
                        for candidate, candidate_source in proposed_with_sources
                        if candidate.entity_type == proposed.entity_type
                        and candidate.field_key == other_field
                        and candidate_source == source_message_id
                    ),
                    None,
                )
                other = (
                    proposed_other
                    if proposed_other is not None
                    else getattr(projection, other_field)
                )
                if other is not None and (
                    (field_key.endswith("_min") and value > other)
                    or (field_key.endswith("_max") and value < other)
                ):
                    conflict = True
                    logger.warning(
                        "conversation_bedroom_fact_rejected reason=invalid_range "
                        "field=%s value=%s other_field=%s other_value=%s source_message_id=%s",
                        field_key,
                        value,
                        other_field,
                        other,
                        source_message_id,
                    )
                    continue
            if field_key in {"bedrooms_min", "bedrooms_max"}:
                logger.info(
                    "conversation_bedroom_fact_store_attempt requirement_id=%s field=%s "
                    "value=%s source_message_id=%s confidence=%s original_text=%r",
                    projection.id,
                    field_key,
                    value,
                    source_message_id,
                    proposed.confidence,
                    proposed.original_text,
                )
            current_fact_query = (
                select(ContextFact)
                .where(
                    ContextFact.entity_type == entity_type,
                    ContextFact.entity_id == entity_id,
                    ContextFact.field_key == field_key,
                    ContextFact.superseded_at.is_(None),
                )
                .with_for_update()
            )
            # Paired range updates must reach the database in one flush;
            # flushing after only the first bound can violate a min <= max
            # constraint even when the final pair is valid. Keep all fact
            # lookups in this loop from flushing a partially applied update.
            with session.no_autoflush:
                current = session.scalar(current_fact_query)
            fact_value = {
                "value": str(value) if isinstance(value, Decimal) else value,
                "original_text": proposed.original_text,
            }
            pending_key = (entity_type, entity_id, field_key)
            pending = pending_facts.get(pending_key)
            if pending is not None:
                if pending.source_message_id and pending.source_message_id != source_message_id:
                    prior_source = session.get(Message, pending.source_message_id)
                    incoming_source = session.get(Message, source_message_id)
                    if (prior_source is not None and incoming_source is not None
                            and incoming_source.created_at < prior_source.created_at):
                        continue
                pending_value = (
                    pending.value_json.get("value")
                    if isinstance(pending.value_json, dict)
                    else pending.value_json
                )
                values_match = (
                    str(pending_value) == str(value)
                    if isinstance(value, Decimal)
                    else pending_value == value
                )
                if values_match:
                    pending.source_message_id = source_message_id
                    pending.value_json = fact_value
                    persisted_fact_count += 1
                    continue
                # A later fact in this transaction replaces the queued value.
                # Retire it before queuing the replacement to satisfy the
                # partial unique index for active entity fields.
                pending.superseded_at = now
            if current is not None:
                if current.source_message_id and current.source_message_id != source_message_id:
                    prior_source = session.get(Message, current.source_message_id)
                    incoming_source = session.get(Message, source_message_id)
                    if (prior_source is not None and incoming_source is not None
                            and incoming_source.created_at < prior_source.created_at):
                        continue
                current_value = current.value_json
                stored_value = (
                    current_value.get("value") if isinstance(current_value, dict) else current_value
                )
                if current.source_type == "admin":
                    values_match = (
                        str(stored_value) == str(value)
                        if isinstance(value, Decimal)
                        else stored_value == value
                    )
                    conflict = conflict or not values_match
                    continue
                values_match = (
                    str(stored_value) == str(value)
                    if isinstance(value, Decimal)
                    else stored_value == value
                )
                if values_match:
                    if current.source_message_id != source_message_id:
                        current.source_message_id = source_message_id
                        current.value_json = fact_value
                    if field_key in {"bedrooms_min", "bedrooms_max"}:
                        logger.info(
                            "conversation_bedroom_fact_store_result outcome=already_current "
                            "field=%s value=%s requirement_id=%s",
                            field_key,
                            value,
                            projection.id,
                        )
                    persisted_fact_count += 1
                    continue
                current.superseded_at = now
            if hasattr(projection, field_key):
                setattr(projection, field_key, value)
            pending = ContextFact(
                contact_id=contact.id,
                entity_type=entity_type,
                entity_id=entity_id,
                field_key=field_key,
                value_json=fact_value,
                confidence=Decimal(str(proposed.confidence)),
                source_type="agent_extraction",
                source_message_id=source_message_id,
                valid_from=now,
            )
            session.add(pending)
            pending_facts[pending_key] = pending
            if field_key in {"bedrooms_min", "bedrooms_max"}:
                logger.info(
                    "conversation_bedroom_fact_store_result outcome=queued "
                    "field=%s value=%s requirement_id=%s",
                    field_key,
                    value,
                    projection.id,
                )
            persisted_fact_count += 1
        logger.info(
            "conversation_structured_facts_persisted conversation_id=%s message_id=%s "
            "received=%s source_valid=%s persisted=%s",
            conversation.id,
            message.id,
            len(proposed_facts),
            len(proposed_with_sources),
            persisted_fact_count,
        )
        return conflict

    def _finish_without_model(self, event_id: uuid.UUID, status: str, error: str) -> None:
        with self.session_factory.begin() as session:
            event = session.get(IntegrationEvent, event_id)
            if event:
                event.status = status
                event.last_error_code = error
                event.processed_at = datetime.now(UTC)
                event.lease_owner = None
                event.lease_expires_at = None

    def _retry_or_dead_letter(self, event_id: uuid.UUID, error: str) -> None:
        with self.session_factory.begin() as session:
            event = session.get(IntegrationEvent, event_id)
            if event:
                event.status = "dead_letter" if event.attempt_count >= 5 else "retry_wait"
                event.last_error_code = error
                event.next_attempt_at = datetime.now(UTC) + timedelta(
                    seconds=min(300, 2**event.attempt_count)
                )
                event.lease_owner = None
                event.lease_expires_at = None
                logger.error(
                    "conversation_event_retry_scheduled event_id=%s reason=%s status=%s attempts=%s",
                    event_id,
                    error,
                    event.status,
                    event.attempt_count,
                )


def run_worker() -> None:
    from app.db.connection import make_engine, make_session_factory
    from app.integrations.bedrock.provider import BedrockLlm, FakeLlm

    settings = Settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(message)s")
    engine = make_engine(settings)
    if settings.bedrock_enabled:
        provider: LlmPort = BedrockLlm(settings)
    elif settings.app_env in {"development", "test"}:
        provider = FakeLlm()
    else:
        raise RuntimeError("fake LLM is restricted to local development")
    worker = ConversationWorker(make_session_factory(engine), provider, settings)
    logger.info(
        "conversation_worker_started app_env=%s provider=%s model=%s settings_mode=%s "
        "interactive_enabled=%s",
        settings.app_env,
        "bedrock" if settings.bedrock_enabled else "fake",
        settings.bedrock_model_id or "deterministic-fake",
        settings.ai_mode,
        settings.openwa_interactive_enabled,
    )
    while True:
        if not worker.process_one():
            import time

            time.sleep(1)


if __name__ == "__main__":
    run_worker()
