from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes.webhooks import router
from app.config.settings import Settings, get_settings
from app.db.base import Base
from app.db.models import (
    Contact,
    Conversation,
    HandoverCase,
    IntegrationEvent,
    Message,
    MessageDeliveryEvent,
)
from app.integrations.openwa.contact_sync import phone_from_contacts
from app.integrations.openwa.webhook_service import _upsert_contact


@pytest.fixture
def db_session_factory() -> Generator[sessionmaker[Session], None, None]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def client(db_session_factory: sessionmaker[Session]) -> TestClient:
    application = FastAPI()
    application.state.engine = db_session_factory.kw["bind"]
    application.state.session_factory = db_session_factory
    application.include_router(router)
    test_settings = Settings(
        app_env="test",
        database_url="sqlite://",
        openwa_enabled=True,
        openwa_webhook_secret=SecretStr("test-webhook-secret"),
    )
    application.dependency_overrides[get_settings] = lambda: test_settings
    return TestClient(application)


def sample_message(body_text: str = "Looking for a two bedroom apartment") -> dict[str, object]:
    return {
        "webhookId": "webhook-instance-id",
        "sessionId": "support",
        "event": "message.received",
        "idempotencyKey": "delivery-123",
        "timestamp": 1_800_000_000_000,
        "payload": {
            "message": {
                "id": "false_919876543210@c.us_abc123",
                "from": "919876543210@c.us",
                "body": body_text,
                "fromMe": False,
                "type": "chat",
                "t": 1_800_000_000,
            }
        },
    }


def test_private_sender_is_persisted_without_inventing_phone(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    event = sample_message()
    event["payload"] = {"message": {"id": "m1", "from": "123456789@lid", "body": "Hello", "type": "chat"}}
    response = client.post("/webhooks/open-wa", headers={"X-Webhook-Secret": "test-webhook-secret"}, json=event)
    assert response.status_code == 202
    with db_session_factory() as session:
        contact = session.scalar(select(Contact))
        conversation = session.scalar(select(Conversation))
        assert contact is not None and contact.phone_e164 is None
        assert contact.provider_chat_id == "123456789@lid"
        assert conversation is not None and conversation.provider_thread_id == "123456789@lid"


def test_phone_mapping_requires_exact_unambiguous_lid() -> None:
    contacts = [{"lid": "123456789@lid", "phoneNumber": "971500000000@c.us"}]
    assert phone_from_contacts(contacts, "123456789@lid") == "+971500000000"
    assert phone_from_contacts(contacts, "987654321@lid") is None
    contacts.append({"lid": "123456789@lid", "phoneNumber": "971511111111"})
    assert phone_from_contacts(contacts, "123456789@lid") is None


def test_later_phone_keeps_existing_private_contact(db_session_factory: sessionmaker[Session]) -> None:
    with db_session_factory.begin() as session:
        first = _upsert_contact(session, "support", None, "123456789@lid")
        original_id = first.id
    with db_session_factory.begin() as session:
        updated = _upsert_contact(session, "support", "+971500000000", "123456789@lid")
        assert updated.id == original_id
        assert updated.phone_e164 == "+971500000000"
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Contact)) == 1


def test_existing_lid_contact_phone_is_upgraded_to_e164(
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory.begin() as session:
        contact = Contact(
            provider_account_id="support",
            provider_chat_id="123456789@lid",
            phone_e164="919563815140",
            consent_status="unknown",
            retention_state="active",
        )
        session.add(contact)
        session.flush()
        original_id = contact.id
    with db_session_factory.begin() as session:
        updated = _upsert_contact(session, "support", "+919563815140", "123456789@lid")
        assert updated.id == original_id
        assert updated.phone_e164 == "+919563815140"
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Contact)) == 1


def test_webhook_defers_name_storage_to_llm_decision(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    first = sample_message("I'm Nirav, need to invest in properties.")
    headers = {"X-Webhook-Secret": "test-webhook-secret"}
    assert client.post("/webhooks/open-wa", headers=headers, json=first).status_code == 202
    second = sample_message("I'm looking to buy")
    second["idempotencyKey"] = "second-delivery"
    second["payload"] = {"message": {"id": "second-message", "from": "919876543210@c.us", "body": "I'm looking to buy", "type": "chat"}}
    assert client.post("/webhooks/open-wa", headers=headers, json=second).status_code == 202
    with db_session_factory() as session:
        contact = session.scalar(select(Contact))
        assert contact is not None and contact.display_name is None


def test_authenticated_message_is_committed_before_ack(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    response = client.post(
        "/webhooks/open-wa",
        headers={"X-Webhook-Secret": "test-webhook-secret"},
        json=sample_message(),
    )

    assert response.status_code == 202
    assert response.json() == {"accepted": True, "duplicate": False}
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Contact)) == 1
        assert session.scalar(select(func.count()).select_from(Conversation)) == 1
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        message = session.scalar(select(Message))
        assert message is not None
        assert message.body_text == "Looking for a two bedroom apartment"
        assert message.sender_type == "customer"
        event = session.scalar(
            select(IntegrationEvent).where(IntegrationEvent.integration == "openwa")
        )
        assert event is not None
        assert event.status == "succeeded"
        processing_event = session.scalar(
            select(IntegrationEvent).where(IntegrationEvent.integration == "app")
        )
        assert processing_event is not None
        assert processing_event.event_type == "conversation.process_message"
        assert processing_event.status == "pending"


def test_closed_conversation_ignores_ack_but_processes_new_question(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    headers = {"X-Webhook-Secret": "test-webhook-secret"}
    assert client.post("/webhooks/open-wa", headers=headers, json=sample_message()).status_code == 202
    with db_session_factory.begin() as session:
        conversation = session.scalar(select(Conversation))
        assert conversation is not None
        conversation.state = "closed"
        conversation.closed_at = datetime.now(UTC)
        session.add(Message(conversation_id=conversation.id, provider_account_id="support",
                            direction="outbound", sender_type="system", message_type="text",
                            body_text="Thanks, I’ve recorded your details.", delivery_status="accepted"))
    ack = sample_message("Okay thanks")
    ack["idempotencyKey"] = "ack-1"
    ack["payload"] = {"message": {"id": "ack-1", "from": "919876543210@c.us", "body": "Okay thanks", "type": "chat"}}
    assert client.post("/webhooks/open-wa", headers=headers, json=ack).status_code == 202
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Conversation)) == 1
        assert session.scalar(select(func.count()).select_from(IntegrationEvent).where(IntegrationEvent.integration == "app")) == 1
    question = sample_message("Can I change my budget?")
    question["idempotencyKey"] = "question-1"
    question["payload"] = {"message": {"id": "question-1", "from": "919876543210@c.us", "body": "Can I change my budget?", "type": "chat"}}
    assert client.post("/webhooks/open-wa", headers=headers, json=question).status_code == 202
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Conversation)) == 2
        assert session.scalar(select(func.count()).select_from(IntegrationEvent).where(IntegrationEvent.integration == "app")) == 2


def test_duplicate_webhook_is_acknowledged_without_duplicate_message(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    headers = {"X-Webhook-Secret": "test-webhook-secret"}
    first = client.post("/webhooks/open-wa", headers=headers, json=sample_message())
    duplicate = client.post("/webhooks/open-wa", headers=headers, json=sample_message())

    assert first.status_code == duplicate.status_code == 202
    assert duplicate.json() == {"accepted": True, "duplicate": True}
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        assert session.scalar(select(func.count()).select_from(IntegrationEvent)) == 2


def test_bad_webhook_secret_is_rejected_before_persistence(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    response = client.post(
        "/webhooks/open-wa",
        headers={"X-Webhook-Secret": "wrong"},
        json=sample_message(),
    )

    assert response.status_code == 401
    with db_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(IntegrationEvent)) == 0


def test_opt_out_is_applied_in_the_inbound_transaction(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    payload = sample_message("STOP")
    payload["idempotencyKey"] = "stop-delivery-1"
    message_container = payload["payload"]
    assert isinstance(message_container, dict)
    message = message_container["message"]
    assert isinstance(message, dict)
    message["id"] = "false_919876543210@c.us_stop-1"
    response = client.post(
        "/webhooks/open-wa",
        headers={"X-Webhook-Secret": "test-webhook-secret"},
        json=payload,
    )
    assert response.status_code == 202
    with db_session_factory() as session:
        contact = session.scalar(select(Contact))
        conversation = session.scalar(select(Conversation))
        handover = session.scalar(select(HandoverCase))
        assert contact is not None and contact.consent_status == "opted_out"
        assert conversation is not None and conversation.state == "admin_owned"
        assert handover is not None and handover.reason_code == "opt_out"


def test_acknowledgement_is_appended_and_updates_delivery_projection(
    client: TestClient, db_session_factory: sessionmaker[Session]
) -> None:
    headers = {"X-Webhook-Secret": "test-webhook-secret"}
    accepted = client.post("/webhooks/open-wa", headers=headers, json=sample_message())
    assert accepted.status_code == 202

    with db_session_factory() as session:
        message = session.scalar(select(Message))
        assert message is not None
        message.direction = "outbound"
        message.sender_type = "system"
        message.provider_message_id = "sent-provider-id"
        session.commit()

    event = {
        "sessionId": "support",
        "event": "ack.changed",
        "timestamp": 1_800_000_100_000,
        "payload": {"ctx": {"id": "sent-provider-id"}, "ack": 3},
    }
    response = client.post("/webhooks/open-wa", headers=headers, json=event)

    assert response.status_code == 202
    with db_session_factory() as session:
        message = session.scalar(select(Message))
        delivery = session.scalar(select(MessageDeliveryEvent))
        assert message is not None
        assert delivery is not None
        assert message.delivery_status == "read"
        assert delivery.status == "read"
