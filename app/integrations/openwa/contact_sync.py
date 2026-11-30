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


def _phone_log_details(phone: str | None) -> tuple[str, int, str]:
    if not phone:
        return "missing", 0, "none"
    digits = phone.lstrip("+")
    return ("plus_prefixed" if phone.startswith("+") else "digits_only", len(digits), digits[-4:])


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
        if contact is None:
            logger.info("openwa_contact_phone_sync_skipped account_id=%s reason=contact_missing", account_id)
            return False
        if contact.phone_e164:
            if not contact.phone_e164.startswith("+"):
                canonical_phone = "+" + contact.phone_e164
                owner = session.scalar(select(Contact.id).where(
                    Contact.provider_account_id == account_id,
                    Contact.phone_e164 == canonical_phone,
                ))
                if owner is None or owner == contact.id:
                    contact.phone_e164 = canonical_phone
                    session.commit()
                    logger.info(
                        "openwa_contact_phone_sync_upgraded account_id=%s contact_id=%s "
                        "stored_phone_format=%s stored_phone_length=%s stored_phone_suffix=%s",
                        account_id, contact.id, *_phone_log_details(contact.phone_e164),
                    )
                    return True
                logger.warning(
                    "openwa_contact_phone_sync_skipped account_id=%s contact_id=%s "
                    "reason=canonical_phone_owned phone_suffix=%s",
                    account_id, contact.id, canonical_phone[-4:],
                )
                return False
            logger.info(
                "openwa_contact_phone_sync_skipped account_id=%s contact_id=%s reason=already_e164",
                account_id, contact.id,
            )
            return False
    client = OpenWaClient(settings)
    try:
        phone = await client.resolve_contact_phone(account_id, chat_id)
    except OpenWaError as exc:
        logger.warning("openwa_contact_phone_sync_failed account_id=%s reason=%s", account_id, exc.code)
        return False
    finally:
        await client.close()

    phone = phone if phone.startswith("+") else f"+{phone}"
    logger.info(
        "openwa_contact_phone_resolved account_id=%s chat_kind=lid "
        "phone_format=%s phone_length=%s phone_suffix=%s",
        account_id, *_phone_log_details(phone),
    )

    try:
        with factory.begin() as session:
            contact = session.scalar(select(Contact).where(
                Contact.provider_account_id == account_id, Contact.provider_chat_id == chat_id
            ).with_for_update())
            if contact is None or contact.phone_e164:
                logger.info(
                    "openwa_contact_phone_sync_skipped account_id=%s reason=contact_changed_during_resolution",
                    account_id,
                )
                return False
            owner = session.scalar(select(Contact.id).where(
                Contact.provider_account_id == account_id,
                Contact.phone_e164.in_((phone, phone[1:])),
            ))
            if owner is not None:
                logger.warning(
                    "openwa_contact_phone_conflict account_id=%s contact_id=%s "
                    "owner_contact_id=%s phone_format=%s phone_length=%s phone_suffix=%s",
                    account_id, contact.id, owner, *_phone_log_details(phone),
                )
                return False
            contact.phone_e164 = phone
            session.flush()
            logger.info(
                "openwa_contact_phone_sync_stored account_id=%s contact_id=%s "
                "phone_format=%s phone_length=%s phone_suffix=%s",
                account_id, contact.id, *_phone_log_details(contact.phone_e164),
            )
        return True
    except IntegrityError:
        logger.warning("openwa_contact_phone_sync_failed account_id=%s reason=integrity_conflict", account_id)
        return False
