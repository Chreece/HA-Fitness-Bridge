"""Bounded credential/identity validation without claiming a live bridge slot."""
from __future__ import annotations

import asyncio
import hashlib

from aiohttp import WSMsgType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.instance_id import async_get as async_get_instance_id

from .validation import bridge_identity


def connection_unique_id(data):
    server_id = bridge_identity(data.get("server_id"), optional=True)
    connection_id = bridge_identity(data.get("connection_id"), optional=True)
    if bool(server_id) != bool(connection_id):
        raise ValueError("Incomplete Fitness connection identity")
    if server_id:
        return f"{server_id}:{connection_id}"
    # Compatibility only for old protocol-v1 servers without persistent IDs.
    # The digest never exposes the credential or a private server address.
    value = data["server_ws_url"] + "\0" + data["bridge_token"]
    return "legacy:" + hashlib.sha256(value.encode()).hexdigest()


async def validate_connection(hass, data):
    session = async_get_clientsession(hass)
    async with asyncio.timeout(12):
        async with session.ws_connect(data["server_ws_url"], max_msg_size=65536) as ws:
            await ws.send_json({
                "type": "bridge/hello", "protocol": 1,
                "instance_id": await async_get_instance_id(hass),
                "token": data["bridge_token"], "validate_only": True,
                "capabilities": ["profile_events"], "service_domains": [],
            })
            reply = await ws.receive()
            if reply.type != WSMsgType.TEXT:
                raise ValueError("Fitness did not accept the bridge credential")
            payload = reply.json()
            if (not isinstance(payload, dict) or payload.get("type") != "bridge/hello/ok"
                    or type(payload.get("protocol")) is not int or payload["protocol"] != 1):
                raise ValueError("Fitness did not accept this bridge protocol")
            result = {**data,
                "server_id": bridge_identity(payload.get("server_id"), optional=True),
                "connection_id": bridge_identity(payload.get("connection_id"), optional=True)}
            connection_unique_id(result)
            return result
