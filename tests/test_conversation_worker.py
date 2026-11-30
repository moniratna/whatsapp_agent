from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config.settings import Settings
from app.conversations.closing import is_closing_acknowledgement, is_finished_statement
from app.db.base import Base
from app.db.models import (
    AgentRunDraft,
    Contact,
    ContextFact,
    Conversation,
    IntegrationEvent,
    Message,
    PropertyRequirement,
)
from app.integrations.bedrock.provider import AssistantDecision, FakeLlm, ProposedFact
from app.skills.loader import Skill
from app.workers.conversation import (
    ConversationWorker,
    _buyer_targeted_followup,
    _extract_property_size,
    _extract_explicit_budget,
    _explicit_currency,
    _requirement_missing_core_fields,
    _seller_closing_response,
    _transcript_requirement_facts,
)


def test_budget_currency_symbols_and_corrections() -> None:
    assert _extract_explicit_budget("$1.5M") == {"budget_max": "1500000.0"}
    assert _extract_explicit_budget("US$1.5M") == {"budget_max": "1500000.0", "currency": "USD"}
    assert _extract_explicit_budget("₹2M")["currency"] == "INR"
    assert _extract_explicit_budget("AED 1000000-1500000")["budget_max"] == "1500000"
    assert _explicit_currency("Not AED its USD") == "USD"
    assert _explicit_currency("not AED") is None
    assert _explicit_currency("$1.5M") is None


def test_property_size_range_and_flexible_answer() -> None:
    assert _extract_property_size("Built-up area 1,500–2,000 sqft") == {
        "size_min": "1500", "size_max": "2000", "size_unit": "sq ft",
        "preferences": {"size_area_type": "built-up area"},
    }
    assert _extract_property_size("around 120 sq m")["size_unit"] == "sq m"
    assert _extract_property_size("2-3 bhk") == {}
    facts = _transcript_requirement_facts([
        {"role": "assistant", "text": "What property size would you prefer?"},
        {"role": "user", "text": "Flexible", "message_id": "answer"},
    ])
    assert any(field == "preferences" and value == {"size_preference": "flexible"}
               for _, field, value, _, _ in facts)


def test_closing_recognizes_finish_and_courtesy_without_masking_new_questions() -> None:
    assert is_finished_statement("Nothing from my side. Let me know if you need any other details?")
    assert is_closing_acknowledgement("Okay thanks")
    assert is_closing_acknowledgement("Sure")
    assert not is_closing_acknowledgement("Sure, can I change my budget?")


def test_location_question_is_not_a_preference_and_later_answer_is_preserved() -> None:
    transcript = [
        {"role": "assistant", "text": "Which areas or communities are you interested in?"},
        {"role": "user", "text": "What are the options?", "message_id": "question"},
        {"role": "assistant", "text": "Which neighborhoods or areas are you interested in?"},
        {"role": "user", "text": "JBR or near Internet city will be good", "message_id": "answer"},
    ]
    locations = [item for item in _transcript_requirement_facts(transcript) if item[1] == "locations"]
    assert len(locations) == 1
    assert locations[0][2] == ["JBR", "near Internet city"]
    assert locations[0][3] == "answer"


def test_location_alternatives_exclude_area_outside_budget() -> None:
    transcript = [
        {"role": "assistant", "text": "Which beachside area would you prefer – JBR, Dubai Marina, or Palm Jumeirah?"},
        {"role": "user", "text": "JBR may be or Dubai Marina. Palm Jumeirah will be out of budget", "message_id": "answer"},
    ]
    locations = [item for item in _transcript_requirement_facts(transcript) if item[1] == "locations"]
    assert len(locations) == 1
    assert locations[0][2] == ["JBR", "Dubai Marina"]


def test_property_type_question_does_not_become_property_type_but_keeps_bedrooms() -> None:
    transcript = [
        {
            "role": "assistant",
            "text": "What type of property are you after and how many bedrooms would you like?",
        },
        {
            "role": "user",
            "text": "What type of property are available? I need 3 bhk",
            "message_id": "bedrooms",
        },
        {
            "role": "assistant",
            "text": "Do you have a preference for the property type?",
        },
        {
            "role": "user",
            "text": "villa with car park",
            "message_id": "villa",
        },
    ]
    facts = _transcript_requirement_facts(transcript)
    assert ("requirement", "property_type", "villa", "villa", "villa with car park") in facts
    assert ("requirement", "bedrooms_min", 3, "bedrooms", "What type of property are available? I need 3 bhk") in facts
    assert ("requirement", "bedrooms_max", 3, "bedrooms", "What type of property are available? I need 3 bhk") in facts
    assert not any(field == "property_type" and "available" in str(value) for _, field, value, _, _ in facts)


def test_bare_bedroom_range_is_extracted_from_customer_reply() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine).begin() as session:
        contact = Contact(provider_account_id="test", phone_e164="+971500000004")
        session.add(contact)
        session.flush()
        conversation = Conversation(contact_id=contact.id, provider_account_id="test", channel="whatsapp")
        session.add(conversation)
        session.flush()
        message = Message(
            conversation_id=conversation.id,
            provider_account_id="test",
            direction="inbound",
            sender_type="customer",
            message_type="text",
            body_text="4-5",
        )
        session.add(message)
        session.flush()
        decision = AssistantDecision(decision="answer", response_text="Thanks", intent="buy", confidence=0.9)
        ConversationWorker._apply_proposed_facts(
            session, contact, conversation, message, decision, datetime.now(UTC), transcript=[], skill_key="buyer"
        )
        requirement = session.scalar(select(PropertyRequirement))
        assert requirement is not None
        assert requirement.bedrooms_min == 4
        assert requirement.bedrooms_max == 5
    engine.dispose()


def test_old_recovered_location_does_not_replace_newer_saved_location() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine).begin() as session:
        now = datetime.now(UTC)
        contact = Contact(provider_account_id="test", phone_e164="+971500000001")
        session.add(contact)
        session.flush()
        conversation = Conversation(contact_id=contact.id, provider_account_id="test", channel="whatsapp")
        session.add(conversation)
        session.flush()
        old = Message(conversation_id=conversation.id, provider_account_id="test", direction="inbound", sender_type="customer", message_type="text", body_text="Dubai Marina", created_at=now - timedelta(minutes=2))
        recent = Message(conversation_id=conversation.id, provider_account_id="test", direction="inbound", sender_type="customer", message_type="text", body_text="JBR", created_at=now - timedelta(minutes=1))
        session.add_all([old, recent])
        session.flush()
        requirement = PropertyRequirement(contact_id=contact.id, conversation_id=conversation.id, transaction_type="buy", locations=[{"label": "JBR"}], preferences={}, status="active", match_readiness="incomplete")
        session.add(requirement)
        session.flush()
        session.add(ContextFact(contact_id=contact.id, entity_type="requirement", entity_id=requirement.id, field_key="locations", value_json={"value": [{"label": "JBR"}]}, confidence=0.95, source_type="agent_extraction", source_message_id=recent.id))
        session.flush()
        decision = AssistantDecision(decision="answer", response_text="Thanks", intent="buy", confidence=0.9)
        transcript = [
            {"role": "assistant", "text": "Which area?"},
            {"role": "user", "text": old.body_text, "message_id": str(old.id)},
        ]
        ConversationWorker._apply_proposed_facts(session, contact, conversation, recent, decision, now, transcript=transcript, skill_key="buyer")
        assert requirement.locations == [{"label": "JBR"}]
    engine.dispose()


def test_seller_closing_requires_owner_and_never_promises_scheduling() -> None:
    requirement = PropertyRequirement(
        transaction_type="sell", locations=[{"label": "Dubai"}], property_type="apartment",
        budget_max=1000, timing_text="1–2 months", preferences={"amenities": ["gym", "pool"]},
    )
    missing = _requirement_missing_core_fields(requirement)
    assert missing == ["ownership or authorization"]
    result = _seller_closing_response("It has gym and a pool", "Any amenities?", missing)
    assert result is not None and "owner" in result[0] and result[1] is False
    result = _seller_closing_response("What will be next step?", "", missing)
    assert result is not None and "haven’t scheduled a viewing or follow-up" in result[0]
    assert result[1] is False
    requirement.preferences = {"amenities": ["gym", "pool"], "ownership_status": "owner"}
    assert _requirement_missing_core_fields(requirement) == []
    result = _seller_closing_response("It has gym and a pool", "Any amenities?", [])
    assert result is not None and result[1] is True
    assert _seller_closing_response("Please speak to an agent", "Any amenities?", []) is None
    assert _seller_closing_response("Can you arrange a viewing?", "Any amenities?", []) is None


def test_buyer_generic_followup_prioritizes_budget_then_timing() -> None:
    generic = "Thanks for sharing those details. What else would you like me to know?"
    assert "budget" in _buyer_targeted_followup(generic, "apartment with pool and gym", ["budget", "timing"], close=False).lower()
    assert "budget" in _buyer_targeted_followup(generic, "What else is possible?", ["budget", "timing"], close=False).lower()
    assert "when" in _buyer_targeted_followup(generic, "2 million", ["timing"], close=False).lower()
    assert _buyer_targeted_followup(generic, "Can I get a mortgage?", ["budget"], close=False) == generic
    assert _buyer_targeted_followup(generic, "That's all", ["budget"], close=True) == generic
    assert _buyer_targeted_followup("What is your budget?", "apartment", ["budget"], close=False) == "What is your budget?"


class ExtractingLlm(FakeLlm):
    def decide(
        self,
        *,
        skill: Skill,
        inbound: str,
        transcript: list[dict[str, str]],
        context: list[dict[str, str]] | None = None,
    ) -> AssistantDecision:
        del skill, inbound, transcript, context
        return AssistantDecision(
            decision="answer",
            response_text="What timing works for you?",
            intent="buy",
            confidence=0.96,
            proposed_facts=[
                ProposedFact(
                    entity_type="requirement",
                    field_key="budget_max",
                    value=2000000,
                    original_text="around AED 2m",
                    confidence=0.97,
                ),
                ProposedFact(
                    entity_type="requirement",
                    field_key="currency",
                    value="AED",
                    original_text="AED 2m",
                    confidence=0.98,
                ),
                ProposedFact(
                    entity_type="requirement",
                    field_key="locations",
                    value="Dubai Marina",
                    original_text="in Dubai Marina",
                    confidence=0.97,
                ),
            ],
        )


def test_shadow_processing_creates_private_draft_without_customer_message(tmp_path: Path) -> None:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        contact = Contact(
            provider_account_id="test",
            phone_e164="+971500000000",
            consent_status="opted_in",
            retention_state="active",
        )
        session.add(contact)
        session.flush()
        conversation = Conversation(
            contact_id=contact.id,
            channel="whatsapp",
            provider_account_id="test",
            state="active_agent",
        )
        session.add(conversation)
        session.flush()
        message = Message(
            conversation_id=conversation.id,
            provider_account_id="test",
            provider_message_id="in-1",
            direction="inbound",
            sender_type="customer",
            message_type="text",
            body_text="I want to buy an apartment",
            delivery_status=None,
        )
        session.add(message)
        session.flush()
        session.add(
            IntegrationEvent(
                integration="app",
                direction="outbound",
                event_type="conversation.process_message",
                external_event_id="process:in-1",
                aggregate_type="conversation",
                aggregate_id=conversation.id,
                payload_json={"message_id": str(message.id)},
                status="pending",
            )
        )
    skills = Path(__file__).parents[1] / "skills"
    worker = ConversationWorker(
        factory,
        FakeLlm(),
        Settings(app_env="test", database_url="sqlite://"),
        skill_directory=skills,
    )
    assert worker.process_one() is True
    with factory() as session:
        assert session.scalar(select(AgentRunDraft)) is not None
        assert session.scalar(select(Message).where(Message.direction == "outbound")) is None
        event = session.scalar(
            select(IntegrationEvent).where(IntegrationEvent.integration == "app")
        )
        assert event is not None and event.status == "succeeded"
    engine.dispose()


def test_high_confidence_facts_update_projection_with_provenance(tmp_path: Path) -> None:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        contact = Contact(
            provider_account_id="test",
            phone_e164="+971500000001",
            consent_status="opted_in",
            retention_state="active",
        )
        session.add(contact)
        session.flush()
        conversation = Conversation(
            contact_id=contact.id,
            channel="whatsapp",
            provider_account_id="test",
            state="active_agent",
        )
        session.add(conversation)
        session.flush()
        message = Message(
            conversation_id=conversation.id,
            provider_account_id="test",
            provider_message_id="in-2",
            direction="inbound",
            sender_type="customer",
            message_type="text",
            body_text="Buying an apartment around AED 2m in Dubai Marina",
        )
        session.add(message)
        session.flush()
        session.add(
            IntegrationEvent(
                integration="app",
                direction="outbound",
                event_type="conversation.process_message",
                external_event_id="process:in-2",
                aggregate_type="conversation",
                aggregate_id=conversation.id,
                payload_json={"message_id": str(message.id)},
                status="pending",
            )
        )
    worker = ConversationWorker(
        factory,
        ExtractingLlm(),
        Settings(app_env="test", database_url="sqlite://"),
        skill_directory=Path(__file__).parents[1] / "skills",
    )
    assert worker.process_one() is True
    with factory() as session:
        requirement = session.scalar(select(PropertyRequirement))
        assert requirement is not None
        assert requirement.transaction_type == "buy"
        assert str(requirement.budget_max) == "2000000.00"
        assert requirement.currency == "AED"
        assert requirement.locations[0]["label"] == "Dubai Marina"
        facts = list(
            session.scalars(select(ContextFact).where(ContextFact.entity_type == "requirement"))
        )
        assert {fact.field_key for fact in facts} == {
            "transaction_type",
            "property_type",
            "budget_max",
            "currency",
            "locations",
        }
        assert all(
            fact.source_type == "agent_extraction" and fact.source_message_id == message.id
            for fact in facts
        )
    engine.dispose()
