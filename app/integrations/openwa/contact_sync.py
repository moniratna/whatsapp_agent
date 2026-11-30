"""Resolve an exact WhatsApp privacy ID only when OpenWA supplies a phone mapping."""

import logging
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import Settings
from app.db.models import Contact
from app.integrations.openwa.client import OpenWaClient, OpenWaError

logger = logging.getLogger("whatsapp_assistant.openwa_contact_sync")
_PHONE = re.compile(r"^\+?([0-9]{5,15})(?:@(?:c\.us|s\.whatsapp\.net))?$")
_LID = re.compile(r"^[0-9]{5,30}@lid$")


def phone_from_contacts(data: object, chat_id: str) -> str | None:
    if not _LID.fullmatch(chat_id) or not isinstance(data, list):
        return None
    numbers = set()
    for item in data:
        if not isinstance(item, dict) or item.get("lid") != chat_id:
            continue
        phone = item.get("phoneNumber")
        match = _PHONE.fullmatch(phone) if isinstance(phone, str) else None
        if match:
            numbers.add("+" + match.group(1))
    return next(iter(numbers)) if len(numbers) == 1 else None


async def sync_contact_phone(
    factory: sessionmaker[Session], settings: Settings, account_id: str, chat_id: str
) -> bool:
    if not _LID.fullmatch(chat_id):
        return False
    with factory() as session:
        contact = session.scalar(select(Contact).where(
            Contact.provider_account_id == account_id, Contact.provider_chat_id == chat_id
        ))
        if contact is None or contact.phone_e164:
            return False
    client = OpenWaClient(settings)
    try:
        phone = await client.resolve_contact_phone(account_id, chat_id)
    except OpenWaError:
        logger.warning("openwa_contact_phone_sync_failed account_id=%s", account_id)
        return False
    finally:
        await client.close()

    try:
        with factory.begin() as session:
            contact = session.scalar(select(Contact).where(
                Contact.provider_account_id == account_id, Contact.provider_chat_id == chat_id
            ).with_for_update())
            if contact is None or contact.phone_e164:
                return False
            owner = session.scalar(select(Contact.id).where(
                Contact.provider_account_id == account_id, Contact.phone_e164 == phone
            ))
            if owner is not None:
                logger.warning("openwa_contact_phone_conflict account_id=%s", account_id)
                return False
            contact.phone_e164 = phone
        return True
    except IntegrityError:
        logger.warning("openwa_contact_phone_sync_failed account_id=%s", account_id)
        return False
