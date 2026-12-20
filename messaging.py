
"""
This module handles low-level communication with the `signal-cli` subprocess.

It provides functions to send direct and group messages, request group info,
and manage the `signal-cli` process reference. It encapsulates the JSON-RPC
protocol details required to interact with `signal-cli`.
"""

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from asyncio.subprocess import Process
from config import settings
from datatypes import ChatMessage, Event, MessageType
from plugin_manager import PENDING_REPLIES
from events import fire_event
from utils import update_chat_history

logger: logging.Logger = logging.getLogger(__name__)

signal_process: Process | None = None


@dataclass
class StyleSpan:
    start: int
    length: int
    style: str


def parse_markdown(text: str) -> tuple[str, list[str]]:
    active_styles: list[StyleSpan] = []

    # Patterns: Monospace, Bold, Italic
    patterns: list[tuple[str, str, int]] = [
        (r"`(.*?)`", "MONOSPACE", 1),
        (r"\*\*(.*?)\*\*", "BOLD", 2),
        (r"\*(.*?)\*", "ITALIC", 1)
    ]

    for pattern, style_name, marker_len in patterns:
        while True:
            match: re.Match[str] | None = re.search(
                pattern, text, flags=re.DOTALL)
            if not match:
                break

            start: int = match.start()
            end: int = match.end()
            content: str | Any = match.group(1)
            content_len: int = len(content)

            # Update OLD styles for Left Marker removal
            for s in active_styles:
                if start < s.start:
                    s.start -= marker_len
                elif start < s.start + s.length:
                    s.length -= marker_len

            # Update OLD styles for Right Marker removal
            right_marker_pos: int = end - 2 * marker_len
            for s in active_styles:
                if right_marker_pos < s.start:
                    s.start -= marker_len
                elif right_marker_pos < s.start + s.length:
                    s.length -= marker_len

            # Add NEW style
            active_styles.append(StyleSpan(start, content_len, style_name))

            # Update text
            text = text[:start] + content + text[end:]

    # Convert to UTF-16 indices for signal-cli
    final_styles: list[str] = []
    for s in active_styles:
        utf16_start = len(text[:s.start].encode("utf-16-le")) // 2
        utf16_length = len(
            text[s.start: s.start + s.length].encode("utf-16-le")) // 2
        final_styles.append(f"{utf16_start}:{utf16_length}:{s.style}")

    return text, final_styles


def set_signal_process(proc: Process) -> None:
    global signal_process
    signal_process = proc


def create_reply(incoming: ChatMessage, text: str, source: str = "Assistant") -> ChatMessage:
    """Creates an outgoing ChatMessage in the same chat as `incoming`."""
    return ChatMessage(
        source=source,
        source_name=source,
        destination=incoming.chat_id,
        group_id=incoming.group_id,
        text=text,
        type=MessageType.CHAT,
        is_outgoing=True,
    )


def create_outgoing(
    text: str,
    destination: str | None = None,
    group_id: str | None = None,
    source: str = "Assistant",
) -> ChatMessage:
    """Creates an outgoing ChatMessage without an incoming context."""
    return ChatMessage(
        source=source,
        source_name=source,
        destination=destination,
        group_id=group_id,
        text=text,
        type=MessageType.CHAT,
        is_outgoing=True,
    )


async def send_signal_direct_message(
    message: str,
    recipient: str,
    attachments: list[str] | None = None,
    wants_answer_callback: Callable[[
        dict[str, Any]], Awaitable[None]] | None = None
) -> None:
    msg: ChatMessage = create_outgoing(message, destination=recipient)
    await send_signal_message(msg, attachments=attachments, wants_answer_callback=wants_answer_callback, update_history=False)


async def send_signal_group_message(
    message: str,
    group_id: str,
    attachments: list[str] | None = None,
    wants_answer_callback: Callable[[
        dict[str, Any]], Awaitable[None]] | None = None
) -> None:
    msg: ChatMessage = create_outgoing(message, group_id=group_id)
    await send_signal_message(msg, attachments=attachments, wants_answer_callback=wants_answer_callback, update_history=False)


async def send_signal_message(
    msg: ChatMessage,
    attachments: list[str] | None = None,
    wants_answer_callback: Callable[[
        dict[str, Any]], Awaitable[None]] | None = None,
    update_history: bool = True,
) -> None:
    """
    Sends a message back via signal-cli JSON-RPC.
    Supports direct messages (recipient) and group messages (group_id).
    If wants_answer_callback is provided, it will be called with the response.
    """
    global signal_process
    if not signal_process:
        logger.error("Signal process not initialized.")
        return
    proc: Process = signal_process

    message: str | None = msg.text
    recipient: str | None = msg.destination
    group_id: str | None = msg.group_id

    raw_message: str = settings.message_prefix + (message if message else "")
    clean_message: str
    styles: list[str]
    clean_message, styles = parse_markdown(raw_message)

    params: dict[str, Any] = {
        "account": settings.signal_account,
        "message": clean_message
    }

    if styles:
        if len(styles) == 1:
            params["textStyle"] = styles[0]
        else:
            params["textStyles"] = styles

    if group_id:
        params["groupId"] = group_id
    else:
        params["recipient"] = [recipient]

    if attachments:
        params["attachment"] = attachments

    request_id = "reply-id"
    if wants_answer_callback:
        request_id = str(uuid.uuid4())
        PENDING_REPLIES[request_id] = wants_answer_callback

    rpc_request: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": "send",
        "params": params,
        "id": request_id
    }
    logger.debug(f"Sending message: {rpc_request}")

    # Write to signal-cli stdin
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(rpc_request).encode('utf-8') + b"\n")
        await proc.stdin.drain()
        if update_history:
            update_chat_history(msg)
        await fire_event(Event.CHAT_MESSAGE_SENT, msg)
    except Exception as e:
        logger.error(f"Failed to send message: {e}")


async def get_group_info(group_id: str, callback: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    """
    Requests group information from signal-cli and calls the callback with the response.
    """
    global signal_process
    if not signal_process:
        logger.error("Signal process not initialized.")
        return

    proc: Process = signal_process
    params: dict[str, Any] = {
        "groupId": group_id
    }

    request_id = str(uuid.uuid4())

    PENDING_REPLIES[request_id] = callback

    rpc_request: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": "listGroups",
        "params": params,
        "id": request_id
    }

    # Write to signal-cli stdin
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(rpc_request).encode('utf-8') + b"\n")
        await proc.stdin.drain()
    except Exception as e:
        logger.error(f"Failed to send message: {e}")


async def call_signal_rpc(method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
    """
    Calls a signal-cli JSON-RPC method and returns its result.

    Raises RuntimeError if signal-cli isn't running or answers with an error,
    and TimeoutError if it doesn't answer in time.
    """
    proc: Process | None = signal_process
    if not proc or proc.stdin is None:
        raise RuntimeError("Signal process not initialized.")

    future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    async def callback(data: dict[str, Any]) -> None:
        if not future.done():
            future.set_result(data)

    request_id = str(uuid.uuid4())
    PENDING_REPLIES[request_id] = callback
    rpc_request: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params,
        "id": request_id
    }
    try:
        proc.stdin.write(json.dumps(rpc_request).encode('utf-8') + b"\n")
        await proc.stdin.drain()
        response: dict[str, Any] = await asyncio.wait_for(future, timeout)
    finally:
        PENDING_REPLIES.pop(request_id, None)

    if "error" in response:
        raise RuntimeError(response["error"].get("message", "unknown signal-cli error"))
    return response.get("result")
