"""
This plugin handles contacts whose safety number (identity key) has changed.

That usually happens when somebody gets a new phone or reinstalls Signal.
signal-cli then blocks messages in both directions until the new key is trusted.

- Blocked contacts are written to `status.json`, so other programs (e.g. the
  chat kiosk) can show a warning.
- The superuser is notified once per changed key.
- The `trust` command accepts the new key. Keys are never trusted automatically.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any

from config import settings
from datatypes import Event
from messaging import call_signal_rpc, send_signal_direct_message
from plugin_manager import register_action, register_command, register_event_handler

logger: logging.Logger = logging.getLogger(__name__)

plugin_id: str = "identity_guard"

STATUS_FILE: str = os.path.join(os.path.dirname(__file__), "status.json")
NAMES_FILE: str = os.path.join(os.path.dirname(__file__), "names.json")

SAFETY_NUMBER_LENGTH: int = 60


def _load_json(path: str) -> dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load {path}: {e}")
    return {}


def _save_json(path: str, data: dict[str, Any]) -> None:
    """Writes atomically, because the kiosk may read the file at any time."""
    tmp_path: str = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception as e:
        logger.error(f"Failed to save {path}: {e}")


# Account UUID -> blocked contact (number, name, safety_number, since, notified)
blocked: dict[str, dict[str, Any]] = _load_json(STATUS_FILE).get("blocked", {})
# Account UUID -> last seen profile name
names: dict[str, str] = _load_json(NAMES_FILE)
_refresh_lock: asyncio.Lock = asyncio.Lock()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _label(contact: dict[str, Any]) -> str:
    """Name and number of a contact, as far as they are known."""
    name: str | None = contact["name"]
    number: str = contact["number"] or contact["uuid"]
    return f"{name} ({number})" if name else number


async def _notify_superuser(contact: dict[str, Any]) -> None:
    recipient: str = contact["number"] or contact["uuid"]
    await send_signal_direct_message(
        f"⚠️ The safety number of {_label(contact)} has changed, probably because of "
        f"a new phone. Messages from and to this contact are blocked.\n\n"
        f"New safety number:\n{contact['safety_number']}\n\n"
        f"Compare it with the one shown on their phone, then accept it with:\n"
        f"{settings.trigger_words[0]}#trust,{recipient}",
        settings.superuser,
    )


async def refresh() -> None:
    """Updates the blocked contacts from signal-cli and reports new ones."""
    async with _refresh_lock:
        identities: list[dict[str, Any]] = await call_signal_rpc("listIdentities", {}) or []
        current: dict[str, dict[str, Any]] = {}
        for identity in identities:
            uuid: str | None = identity.get("uuid")
            if identity.get("trustLevel") != "UNTRUSTED" or not uuid:
                continue
            safety_number: str = identity.get("safetyNumber") or ""
            previous: dict[str, Any] = blocked.get(uuid, {})
            current[uuid] = {
                "uuid": uuid,
                "number": identity.get("number"),
                "name": names.get(uuid),
                "safety_number": safety_number,
                "since": identity.get("addedTimestamp"),
                "notified": previous.get("notified", False)
                and previous.get("safety_number") == safety_number,
            }

        new_contacts: list[dict[str, Any]] = [
            c for c in current.values() if not c["notified"]]
        for contact in new_contacts:
            contact["notified"] = True

        if current != blocked or not os.path.exists(STATUS_FILE):
            blocked.clear()
            blocked.update(current)
            _save_json(STATUS_FILE, {"blocked": blocked})

    for contact in new_contacts:
        logger.warning(f"Safety number changed, contact is blocked: {_label(contact)}")
        await _notify_superuser(contact)


async def _refresh_logged() -> None:
    try:
        await refresh()
    except Exception as e:
        logger.error(f"Could not check safety numbers: {e!r}")


@register_event_handler(plugin_id, Event.POST_STARTUP)
async def on_startup() -> None:
    # Startup handlers run before signal-cli's output is read, so waiting for
    # the answer here would block until the timeout.
    global _startup_task
    _startup_task = asyncio.create_task(_startup_check())


_startup_task: asyncio.Task[None] | None = None


async def _startup_check() -> None:
    """signal-cli can take a while to start on a Raspberry Pi, so retry."""
    for _ in range(5):
        try:
            await refresh()
            return
        except TimeoutError:
            logger.info("signal-cli is not answering yet, retrying.")
        except Exception as e:
            logger.error(f"Could not check safety numbers: {e!r}")
            return
    logger.error("Could not check safety numbers: signal-cli did not answer.")


@register_event_handler(plugin_id, Event.TIMER)
async def on_timer() -> None:
    """Notices when a blocked contact was trusted by other means."""
    if blocked:
        await _refresh_logged()


@register_action(
    plugin_id,
    name="Remember contact names",
    jsonpath="$.params.envelope.sourceName",
    filter=lambda match: bool(match.value),
)
async def action_remember_name(data: dict[str, Any]) -> bool:
    """Blocked messages don't carry a name, so remember it beforehand."""
    envelope: dict[str, Any] = data["params"]["envelope"]
    uuid: str | None = envelope.get("sourceUuid")
    name: str = envelope["sourceName"]
    if uuid and names.get(uuid) != name:
        names[uuid] = name
        _save_json(NAMES_FILE, names)
    return False


@register_action(
    plugin_id,
    name="Received message with untrusted identity",
    jsonpath="$.params.exception.type",
    filter=lambda match: match.value == "UntrustedIdentityException",
)
async def action_receive_blocked(data: dict[str, Any]) -> bool:
    await _refresh_logged()
    return False


@register_action(
    plugin_id,
    name="Sending failed because of untrusted identity",
    jsonpath="$.result.results[*].type",
    filter=lambda match: match.value == "IDENTITY_FAILURE",
)
async def action_send_blocked(data: dict[str, Any]) -> bool:
    await _refresh_logged()
    return False


@register_command(
    plugin_id, "trust",
    "Accepts the changed safety number of a contact. Without params, lists blocked contacts.\n"
    "    Params: <number> [safety number, marks the contact as verified]")
async def cmd_trust(chat_id: str, params: list[str], prompt: str | None) -> tuple[str, list[str]]:
    """Trusts the new key of a blocked contact."""
    shown: dict[str, str] = {u: c["safety_number"] for u, c in blocked.items()}
    try:
        await refresh()
    except Exception as e:
        return f"❌ Could not check safety numbers: {e!r}", []

    if not params:
        if not blocked:
            return "✅ No contact is blocked.", []
        lines: list[str] = [
            f"{_label(c)}\n{c['safety_number']}" for c in blocked.values()]
        return "⚠️ Blocked because of a changed safety number:\n\n" + "\n\n".join(lines), []

    contact: dict[str, Any] | None = next(
        (c for c in blocked.values() if params[0] in (c["number"], c["uuid"])), None)
    if contact is None:
        return f"ℹ️ {params[0]} is not blocked. Nothing was changed.", []

    rpc_params: dict[str, Any] = {"recipient": contact["number"] or contact["uuid"]}
    entered: str = _digits(prompt or "")
    if prompt:
        if len(entered) != SAFETY_NUMBER_LENGTH or entered != _digits(contact["safety_number"]):
            return (f"⛔ That is not the safety number of {_label(contact)}. "
                    "Nothing was changed."), []
        rpc_params["verifiedSafetyNumber"] = entered
    elif shown.get(contact["uuid"]) != contact["safety_number"]:
        # Only accept a key the superuser had a chance to look at.
        return (f"⛔ The safety number of {_label(contact)} has just changed. "
                f"Nothing was trusted. Please check the new one and try again:\n"
                f"{contact['safety_number']}"), []
    else:
        rpc_params["trustAllKnownKeys"] = True

    try:
        await call_signal_rpc("trust", rpc_params)
        await refresh()
    except Exception as e:
        return f"❌ Could not trust {_label(contact)}: {e!r}", []
    if contact["uuid"] in blocked:
        return f"❌ {_label(contact)} is still blocked.", []
    logger.info(f"Trusted new safety number of {_label(contact)}")
    return (f"✅ {_label(contact)} is trusted again. Messages sent while the contact "
            "was blocked may have to be sent again."), []
