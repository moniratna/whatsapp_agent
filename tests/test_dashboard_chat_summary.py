from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import dashboard
from app.config.settings import Settings, get_settings
from app.db.base import Base
from app.db.models import AdminUser, Contact, Conversation, Message


def test_summary_is_authorized_and_uses_only_latest_visible_messages(monkeypatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    now = datetime.now(UTC)
    with factory.begin() as session:
        contact = Contact(provider_account_id="test", phone_e164="+971500000000")
        admin = AdminUser(subject_id="admin", email="admin@example.test", role="admin")
        session.add_all([contact, admin])
        session.flush()
        old = Conversation(contact_id=contact.id, channel="whatsapp", provider_account_id="test", updated_at=now - timedelta(days=1))
        latest = Conversation(contact_id=contact.id, channel="whatsapp", provider_account_id="test", updated_at=now)
        session.add_all([old, latest])
        session.flush()
        session.add_all([
            Message(conversation_id=old.id, provider_account_id="test", direction="inbound", sender_type="customer", body_text="Old chat"),
            Message(conversation_id=latest.id, provider_account_id="test", direction="inbound", sender_type="customer", body_text="I need two bedrooms"),
            Message(conversation_id=latest.id, provider_account_id="test", direction="outbound", sender_type="admin", sender_admin_id=admin.id, body_text="Unsent draft", delivery_status="pending"),
        ])
        contact_id = str(contact.id)

    seen = []

    class Summarizer:
        def __init__(self, settings):
            pass

        def summarize(self, messages):
            seen.extend(messages)
            return "Customer wants two bedrooms."

    monkeypatch.setattr(dashboard, "BedrockChatSummarizer", Summarizer)
    app = FastAPI()
    app.state.session_factory = factory
    app.include_router(dashboard.router)
    app.dependency_overrides[get_settings] = lambda: Settings(dashboard_api_key=SecretStr("test-key"))
    with TestClient(app) as client:
        path = f"/api/v1/dashboard/customers/{contact_id}/chat-summary"
        assert client.post(path).status_code == 401
        response = client.post(path, headers={"X-Dashboard-Key": "test-key"})
        assert response.status_code == 200
        assert response.json() == {"summary": "Customer wants two bedrooms.", "messageCount": 1, "truncated": False}
    assert seen == [{"speaker": "customer", "text": "I need two bedrooms"}]
    engine.dispose()
