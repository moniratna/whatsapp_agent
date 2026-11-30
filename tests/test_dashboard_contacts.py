from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes.dashboard import _customer
from app.db.base import Base
from app.db.models import Contact, ContextFact, Conversation, Message, PropertyRequirement


def test_customer_bedrooms_displays_range_and_open_bounds() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        contact = Contact(provider_account_id="test", provider_chat_id="bedroom-test@lid")
        session.add(contact)
        session.flush()
        requirement = PropertyRequirement(contact_id=contact.id, transaction_type="buy", property_type="villa", bedrooms_min=2, bedrooms_max=3, preferences={"amenities": ["pool", "gym"]}, status="active")
        session.add(requirement)
        session.flush()
        assert _customer(session, contact)["bedrooms"] == "2–3"
        assert _customer(session, contact)["preferences"] == {"amenities": ["pool", "gym"]}
        requirement.bedrooms_max = 2
        assert _customer(session, contact)["bedrooms"] == "2"
        requirement.bedrooms_max = None
        assert _customer(session, contact)["bedrooms"] == "2+"
        requirement.bedrooms_min, requirement.bedrooms_max = None, 3
        assert _customer(session, contact)["bedrooms"] == "Up to 3"
        requirement.property_type = "plot"
        assert _customer(session, contact)["bedrooms"] == "Not applicable"
    engine.dispose()


def test_customer_without_name_or_phone_has_safe_display_values() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        contact = Contact(provider_account_id="test", provider_chat_id="123456@lid")
        session.add(contact)
        session.commit()
        customer = _customer(session, contact)
        assert customer["name"] == "WhatsApp contact"
        assert customer["phone"] == "Not shared"
        assert customer["initials"] == "WC"
    engine.dispose()


def test_customer_history_keeps_old_and_new_values_with_sources() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        contact = Contact(provider_account_id="test", provider_chat_id="123456@lid")
        session.add(contact)
        session.flush()
        conversation = Conversation(contact_id=contact.id, provider_account_id="test", channel="whatsapp")
        session.add(conversation)
        session.flush()
        message = Message(conversation_id=conversation.id, provider_account_id="test", direction="inbound", sender_type="customer", message_type="text", body_text="My budget is 1200")
        session.add(message)
        session.flush()
        now = datetime.now(UTC)
        session.add_all([
            ContextFact(contact_id=contact.id, entity_type="requirement", entity_id=conversation.id, field_key="budget_max", value_json={"value": "1000"}, source_type="agent_extraction", valid_from=now - timedelta(days=1), superseded_at=now),
            ContextFact(contact_id=contact.id, entity_type="requirement", entity_id=conversation.id, field_key="budget_max", value_json={"value": "1200"}, source_type="agent_extraction", source_message_id=message.id, valid_from=now),
        ])
        session.commit()
        assert "fieldHistory" not in _customer(session, contact)
        customer = _customer(session, contact, include_history=True)
        latest = customer["fieldHistory"][0]
        assert latest["previousValue"] == "1000"
        assert latest["value"] == "1200"
        assert latest["sourceMessage"] == "My budget is 1200"
        assert customer["confidence"] is None
    engine.dispose()
