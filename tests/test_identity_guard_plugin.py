import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import messaging
import plugins.identity_guard.main as guard
from datatypes import Action
from plugin_manager import PENDING_REPLIES, PLUGIN_ACTIONS

NEW: str = " ".join(["12345"] * 12)
OTHER: str = " ".join(["54321"] * 12)


class FakeSignal:
    """Stands in for signal-cli's identity store."""

    def __init__(self) -> None:
        self.level: str = "UNTRUSTED"
        self.safety_number: str = NEW
        self.trust_calls: list[dict[str, Any]] = []

    async def __call__(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        if method == "trust":
            self.trust_calls.append(params)
            self.level = "TRUSTED_UNVERIFIED"
            return {}
        return [
            {"number": "+431", "uuid": "u1", "safetyNumber": self.safety_number,
             "trustLevel": self.level, "addedTimestamp": 1},
            {"number": "+432", "uuid": "u2", "safetyNumber": OTHER,
             "trustLevel": "TRUSTED_UNVERIFIED", "addedTimestamp": 1},
        ]


@pytest.fixture
def signal(tmp_path, monkeypatch):
    fake = FakeSignal()
    monkeypatch.setattr(guard, "STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setattr(guard, "NAMES_FILE", str(tmp_path / "names.json"))
    monkeypatch.setattr(guard, "blocked", {})
    monkeypatch.setattr(guard, "names", {"u1": "Anna"})
    monkeypatch.setattr(guard, "_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(guard, "call_signal_rpc", fake)
    monkeypatch.setattr(guard, "send_signal_direct_message", AsyncMock())
    return fake


def status() -> dict[str, Any]:
    with open(guard.STATUS_FILE) as f:
        return json.load(f)["blocked"]


def matching(data: dict[str, Any]) -> list[str]:
    actions: list[Action] = [a for a in PLUGIN_ACTIONS if a.origin == "plugin:identity_guard"]
    return [a.name for a in actions if a.matches(data)]


def test_actions_match_signal_cli_output():
    received = {"params": {"exception": {"type": "UntrustedIdentityException"},
                           "envelope": {"sourceName": "", "sourceUuid": "u1"}}}
    sent = {"result": {"results": [{"type": "SUCCESS"}, {"type": "IDENTITY_FAILURE"}]}, "id": "reply-id"}
    assert matching(received) == ["Received message with untrusted identity"]
    assert matching(sent) == ["Sending failed because of untrusted identity"]
    assert matching({"result": {"results": [{"type": "SUCCESS"}]}}) == []
    assert matching({"params": {"exception": {"type": "ProtocolNoSessionException"}}}) == []


@pytest.mark.asyncio
async def test_notifies_once_per_key(signal):
    await guard.action_receive_blocked({})
    await guard.action_send_blocked({})
    guard.send_signal_direct_message.assert_awaited_once()
    text, recipient = guard.send_signal_direct_message.call_args[0]
    assert "Anna (+431)" in text and NEW in text
    assert recipient == guard.settings.superuser
    assert list(status()) == ["u1"]

    signal.safety_number = OTHER
    await guard.refresh()
    assert guard.send_signal_direct_message.await_count == 2


@pytest.mark.asyncio
async def test_trust(signal):
    await guard.refresh()
    reply, _ = await guard.cmd_trust("chat", ["+431"], None)
    assert "trusted again" in reply
    assert signal.trust_calls == [{"recipient": "+431", "trustAllKnownKeys": True}]
    assert status() == {}


@pytest.mark.asyncio
async def test_trust_verified(signal):
    await guard.refresh()
    reply, _ = await guard.cmd_trust("chat", ["+431"], OTHER)
    assert "not the safety number" in reply
    reply, _ = await guard.cmd_trust("chat", ["+431"], "no digits")
    assert "not the safety number" in reply
    assert signal.trust_calls == []
    await guard.cmd_trust("chat", ["+431"], NEW)
    assert signal.trust_calls == [
        {"recipient": "+431", "verifiedSafetyNumber": NEW.replace(" ", "")}]


@pytest.mark.asyncio
async def test_trust_refuses_key_that_was_not_shown(signal):
    await guard.refresh()
    signal.safety_number = OTHER
    reply, _ = await guard.cmd_trust("chat", ["+431"], None)
    assert "just changed" in reply and OTHER in reply
    assert signal.trust_calls == []


@pytest.mark.asyncio
async def test_trust_list_and_unknown_number(signal):
    reply, _ = await guard.cmd_trust("chat", [], None)
    assert "Anna (+431)" in reply
    reply, _ = await guard.cmd_trust("chat", ["+432"], None)
    assert "not blocked" in reply
    assert signal.trust_calls == []


@pytest.mark.asyncio
async def test_remembers_names(signal):
    await guard.action_remember_name(
        {"params": {"envelope": {"sourceUuid": "u2", "sourceName": "Eva"}}})
    with open(guard.NAMES_FILE) as f:
        assert json.load(f) == {"u1": "Anna", "u2": "Eva"}


@pytest.mark.asyncio
async def test_startup_does_not_wait_for_signal(signal, monkeypatch):
    async def hang(*_: Any) -> None:
        await asyncio.Event().wait()
    monkeypatch.setattr(guard, "call_signal_rpc", hang)
    await asyncio.wait_for(guard.on_startup(), 1)
    guard._startup_task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, ok", [({"result": [1]}, True), ({"error": {"message": "bad"}}, False)])
async def test_call_signal_rpc(answer, ok):
    proc = MagicMock()
    proc.stdin.drain = AsyncMock()

    def write(raw: bytes) -> None:
        request = json.loads(raw)
        asyncio.get_running_loop().create_task(PENDING_REPLIES[request["id"]](answer))
    proc.stdin.write = write
    with patch.object(messaging, "signal_process", proc):
        if ok:
            assert await messaging.call_signal_rpc("listIdentities", {}) == [1]
        else:
            with pytest.raises(RuntimeError, match="bad"):
                await messaging.call_signal_rpc("trust", {})
    assert PENDING_REPLIES == {}
