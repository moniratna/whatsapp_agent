import json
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


def test_summary_is_authorized_and_uses_full_visible_history(monkeypatch) -> None:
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
        old_messages = [
            Message(
                conversation_id=old.id,
                provider_account_id="test",
                direction="inbound",
                sender_type="customer",
                body_text=("Old chat " + str(index) + " " + ("x" * 1100 if index == 0 else "")),
                created_at=now - timedelta(hours=2) + timedelta(seconds=index),
            )
            for index in range(81)
        ]
        session.add_all(old_messages + [
            Message(conversation_id=latest.id, provider_account_id="test", direction="inbound", sender_type="customer", body_text="I need two bedrooms", created_at=now),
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
        assert response.json() == {
            "summary": "Customer wants two bedrooms.",
            "messageCount": 82,
            "conversationCount": 2,
            "truncated": False,
        }
    assert len(seen) == 82
    assert seen[0]["text"].startswith("Old chat 0 ")
    assert len(seen[0]["text"]) > 1000
    assert seen[-1] == {"speaker": "customer", "text": "I need two bedrooms"}
    engine.dispose()


def test_bedrock_summary_chunks_full_transcript_without_dropping_messages() -> None:
    from app.analytics.chat_summary import BedrockChatSummarizer

    class FakeBedrock:
        def __init__(self):
            self.calls = []

        def converse(self, **kwargs):
            self.calls.append(kwargs)
            return {"output": {"message": {"content": [{"text": f"summary {len(self.calls)}"}]}}}

    summarizer = BedrockChatSummarizer.__new__(BedrockChatSummarizer)
    summarizer.client = FakeBedrock()
    summarizer.model_id = "test-model"
    messages = [{"speaker": "customer", "text": f"Message {index}"} for index in range(81)]

    assert summarizer.summarize(messages) == "summary 4"
    assert summarizer.client.calls[-1]["inferenceConfig"]["maxTokens"] == 900
    assert "250 words" in summarizer.client.calls[-1]["system"][0]["text"]
    first_pass = [
        item["text"]
        for call in summarizer.client.calls[:3]
        for item in json.loads(call["messages"][0]["content"][0]["text"])
    ]
    assert first_pass == [f"Message {index}" for index in range(81)]
