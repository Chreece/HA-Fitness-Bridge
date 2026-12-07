"""Connection and pairing regressions against real Home Assistant Core 2026.12.

Core's config-flow manager, indexed entry store, updates and migration are real.
Only the HTTP/WebSocket client boundary and starting the newly configured runtime
are replaced. No Home Assistant server, user credential or hardware is contacted.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import ClientConnectionError, WSMessage, WSMsgType
import pytest
import pytest_asyncio

pytest.importorskip("homeassistant")

from homeassistant import config_entries, loader
from homeassistant.exceptions import Unauthorized
from custom_components.fitness_bridge import client as client_module
from custom_components.fitness_bridge import config_flow, connection, pairing
from custom_components.fitness_bridge.const import DOMAIN
from core_helpers import create_hass, close_hass


URL_A = "wss://fitness-a.example.test/api/v1/bridge/home-assistant"
URL_B = "wss://fitness-b.example.test/api/v1/bridge/home-assistant"
TOKEN_A = "fixture-account-a-token-000000000000"
TOKEN_B = "fixture-account-b-token-000000000000"
TICKET = "fixture-pairing-ticket-0000000000000000000000"


def data(url=URL_A, token=TOKEN_A, **extra):
    return {"server_ws_url": url, "bridge_token": token,
            "allowed_service_domains": ["light", "tts"],
            "entity_mirror_enabled": False, **extra}


def hello(server="server-a", ident="account-a", **extra):
    return {"type": "bridge/hello/ok", "protocol": 1,
            "server_id": server, "connection_id": ident, **extra}


class WireSocket:
    def __init__(self, owner, url):
        self.owner, self.url = owner, url
        self.messages = []
        self.closed = False

    async def send_json(self, message):
        self.messages.append(deepcopy(message))

    async def receive(self):
        await asyncio.sleep(0)
        key = self.url, self.messages[0]["token"]
        reply = self.owner.replies.get(key)
        if reply is None:
            raise ClientConnectionError("Fixture endpoint unavailable")
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, WSMessage):
            return reply
        return WSMessage(WSMsgType.TEXT, json.dumps(reply), "")


class SocketContext:
    def __init__(self, socket):
        self.socket = socket

    async def __aenter__(self):
        return self.socket

    async def __aexit__(self, *exc):
        self.socket.closed = True
        if callback := getattr(self.socket.owner, "on_exit", None):
            callback()


class HttpContext:
    def __init__(self, body, status):
        self.status = status
        self.raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.content = self
        self.closed = False
        self.read_limits = []

    async def read(self, limit):
        self.read_limits.append(limit)
        await asyncio.sleep(0)
        return self.raw[:limit]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True


class WireSession:
    def __init__(self):
        self.replies = {}
        self.sockets = []
        self.socket_options = []
        self.redemptions = {}
        self.posts = []
        self.responses = []

    def ws_connect(self, url, **options):
        socket = WireSocket(self, url)
        self.sockets.append(socket)
        self.socket_options.append(options)
        return SocketContext(socket)

    def post(self, url, **options):
        self.posts.append((url, deepcopy(options)))
        body, status = self.redemptions.get((url, options["json"]["ticket"]), ({"error": "denied"}, 403))
        response = HttpContext(body, status)
        self.responses.append(response)
        return response

    def allow(self, url=URL_A, token=TOKEN_A, *, server="server-a", ident="account-a"):
        self.replies[url, token] = hello(server, ident)

    def redeem(self, *, origin="https://fitness-a.example.test", url=URL_A, token=TOKEN_A,
               server="server-a", ident="account-a", ticket=TICKET, status=200, raw=None):
        body = raw if raw is not None else {"server_ws_url": url, "bridge_token": token,
                                           "server_id": server, "connection_id": ident}
        self.redemptions[origin + "/fitness-auth/ha/redeem", ticket] = body, status


class PairClient:
    def __init__(self, *, admin=True):
        self.user = SimpleNamespace(is_admin=admin)
        self.future = asyncio.get_running_loop().create_future()
        self.results = []

    def send_result(self, message_id, result):
        self.results.append((message_id, result))
        self.future.set_result(result)

    def async_handle_exception(self, message, error):
        self.future.set_exception(error)


class CoreSetup:
    def __init__(self, hass, wire):
        self.hass, self.wire = hass, wire

    @property
    def entries(self):
        return self.hass.config_entries.async_entries(DOMAIN)

    def snapshot(self):
        return {entry.entry_id: {"data": deepcopy(dict(entry.data)), "options": deepcopy(dict(entry.options)),
                    "unique_id": entry.unique_id, "version": entry.version, "title": entry.title}
                for entry in self.entries}

    async def manual(self, values):
        flow = self.hass.config_entries.flow
        menu = await flow.async_init(DOMAIN, context={"source": "user"})
        form = await flow.async_configure(menu["flow_id"], {"next_step_id": "manual"})
        return await flow.async_configure(form["flow_id"], {**values,
            "allowed_service_domains": ",".join(values["allowed_service_domains"])})

    async def placeholder(self):
        flow = self.hass.config_entries.flow
        menu = await flow.async_init(DOMAIN, context={"source": "user"})
        result = await flow.async_configure(menu["flow_id"], {"next_step_id": "pair"})
        assert result["type"] == "create_entry", result
        return result["result"]

    async def pair(self, *, origin="https://fitness-a.example.test", ticket=TICKET):
        client = PairClient()
        pairing.pair(self.hass, client, {"id": 71, "type": "fitness_bridge/pair",
                     "fitness_url": origin, "ticket": ticket})
        result = await asyncio.wait_for(client.future, 5)
        assert client.results == [(71, result)]
        return result

    def existing(self, entry_id, values, *, version=1, unique_id=None, options=None):
        entry = config_entries.ConfigEntry(
            domain=DOMAIN, title=entry_id, entry_id=entry_id, version=version, minor_version=1,
            source=config_entries.SOURCE_USER,
            unique_id=unique_id or connection.connection_unique_id(values),
            data=values, options=options or {}, discovery_keys=MappingProxyType({}), subentries_data=[])
        self.hass.config_entries._entries[entry_id] = entry
        return entry


@pytest_asyncio.fixture
async def core(tmp_path, monkeypatch):
    # Let the real loader read the integration manifest while avoiding unrelated
    # HTTP/zeroconf/bootstrap setup; these tests start only its config-flow code.
    (tmp_path / "custom_components").symlink_to(Path(__file__).parents[1] / "custom_components", target_is_directory=True)
    hass = await create_hass(tmp_path)
    hass.data[loader.DATA_COMPONENTS][DOMAIN + ".config_flow"] = config_flow
    monkeypatch.setattr(hass.config_entries, "async_setup", AsyncMock(return_value=True))
    wire = WireSession()
    monkeypatch.setattr(connection, "async_get_clientsession", lambda hass: wire)
    monkeypatch.setattr(pairing, "async_get_clientsession", lambda hass: wire)
    try:
        yield CoreSetup(hass, wire)
    finally:
        await close_hass(hass)


@pytest.mark.asyncio
async def test_validation_authenticates_without_claiming_live_connection(core):
    core.wire.allow()
    result = await connection.validate_connection(core.hass, data())
    assert result["server_id"] == "server-a"
    assert result["connection_id"] == "account-a"
    socket = core.wire.sockets[0]
    assert socket.closed
    assert len(socket.messages) == 1
    message = socket.messages[0]
    assert message["type"] == "bridge/hello"
    assert message["validate_only"] is True
    assert message["service_domains"] == []
    assert message["instance_id"]
    assert core.wire.socket_options == [{"max_msg_size": 65536}]
    assert not core.entries


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    {"type": "bridge/error", "protocol": 1},
    hello(protocol=2), hello(protocol="1"), hello(protocol=True),
    hello(connection_id=""), hello(server_id="unsafe/id"),
    WSMessage(WSMsgType.TEXT, "not-json", ""),
    WSMessage(WSMsgType.CLOSE, 4003, "denied"),
], ids=["refused", "wrong-version", "string-version", "boolean-version", "partial-identity",
        "invalid-identity", "invalid-json", "closed"])
async def test_invalid_handshake_never_creates_entry(core, reply):
    core.wire.replies[URL_A, TOKEN_A] = reply
    before = core.snapshot()
    result = await core.manual(data())
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_config"}
    assert core.snapshot() == before
    assert core.wire.sockets[0].closed


@pytest.mark.asyncio
async def test_two_servers_with_same_connection_label_are_independent(core):
    core.wire.allow()
    core.wire.allow(URL_B, TOKEN_B, server="server-b", ident="account-a")
    first = await core.manual(data())
    second = await core.manual(data(URL_B, TOKEN_B))
    assert first["type"] == second["type"] == "create_entry"
    assert {entry.unique_id for entry in core.entries} == {"server-a:account-a", "server-b:account-a"}
    assert first["result"].data["bridge_token"] == TOKEN_A
    assert second["result"].data["bridge_token"] == TOKEN_B


@pytest.mark.asyncio
async def test_two_accounts_on_same_endpoint_are_distinct_connections(core):
    core.wire.allow()
    core.wire.allow(URL_A, TOKEN_B, ident="account-b")
    first = await core.manual(data())
    second = await core.manual(data(URL_A, TOKEN_B))
    assert first["type"] == second["type"] == "create_entry"
    assert {entry.unique_id for entry in core.entries} == {"server-a:account-a", "server-a:account-b"}
    assert len(core.entries) == 2


@pytest.mark.asyncio
async def test_exact_legacy_setup_is_rejected_before_any_validation_socket(core):
    core.existing("legacy", data(), unique_id="legacy-original")
    before = core.snapshot()
    result = await core.manual(data())
    assert result["type"] == "abort" and result["reason"] == "already_configured"
    assert not core.wire.sockets
    assert core.snapshot() == before


@pytest.mark.asyncio
async def test_authenticated_duplicate_by_alias_keeps_original_entry(core):
    core.wire.allow()
    first = await core.manual(data())
    alias = "wss://alias.example.test/api/v1/bridge/home-assistant"
    core.wire.allow(alias, TOKEN_B)
    before = core.snapshot()
    duplicate = await core.manual(data(alias, TOKEN_B))
    assert duplicate["type"] == "abort" and duplicate["reason"] == "already_configured"
    assert core.snapshot() == before
    assert core.entries[0] is first["result"]
    assert core.wire.sockets[-1].messages[0]["validate_only"] is True


@pytest.mark.asyncio
async def test_pairing_placeholders_are_independent_and_only_one_is_consumed(core):
    existing = core.existing("existing", data(server_id="server-a", connection_id="account-a"))
    first = await core.placeholder()
    second = await core.placeholder()
    assert first.unique_id != second.unique_id
    assert first.unique_id.startswith("pending:") and second.unique_id.startswith("pending:")
    before = core.snapshot()[existing.entry_id]
    core.wire.allow(URL_A, TOKEN_B, ident="account-b")
    core.wire.redeem(token=TOKEN_B, ident="account-b")
    result = await core.pair()
    assert result["entry_id"] == min(first.entry_id, second.entry_id)
    assert len(core.entries) == 3
    assert sum(not entry.data.get("server_ws_url") for entry in core.entries) == 1
    assert core.snapshot()[existing.entry_id] == before
    created = core.hass.config_entries.async_get_entry(result["entry_id"])
    assert created.unique_id == "server-a:account-b"
    assert created.data["bridge_token"] == TOKEN_B


@pytest.mark.asyncio
@pytest.mark.parametrize("other_server", [False, True], ids=["same-endpoint-other-account", "other-server"])
async def test_oauth_creates_import_entry_without_overwriting_sole_connection(core, other_server):
    old = core.existing("existing", data(server_id="server-a", connection_id="account-a"))
    before = core.snapshot()[old.entry_id]
    url, origin, server = (URL_B, "https://fitness-b.example.test", "server-b") if other_server else (URL_A, "https://fitness-a.example.test", "server-a")
    core.wire.allow(url, TOKEN_B, server=server, ident="account-b")
    core.wire.redeem(origin=origin, url=url, token=TOKEN_B, server=server, ident="account-b")
    result = await core.pair(origin=origin)
    assert result["paired"] is True and result["entry_id"] != old.entry_id
    assert len(core.entries) == 2
    assert core.snapshot()[old.entry_id] == before
    created = core.hass.config_entries.async_get_entry(result["entry_id"])
    assert created.unique_id == server + ":account-b"
    assert created.source == config_entries.SOURCE_IMPORT
    assert created.data["bridge_token"] == TOKEN_B
    assert len(core.wire.sockets) == 2  # Redeem validation plus the real import flow.
    assert all(socket.messages[0]["validate_only"] is True and socket.closed for socket in core.wire.sockets)
    assert core.wire.posts[0][1]["allow_redirects"] is False


@pytest.mark.asyncio
async def test_oauth_repeated_authenticated_connection_reuses_only_exact_identity(core):
    old = core.existing("exact", data(server_id="server-a", connection_id="account-a"),
                        options={"entity_mirror_enabled": False})
    blank = await core.placeholder()
    core.wire.allow()
    core.wire.redeem()
    result = await core.pair()
    assert result["entry_id"] == old.entry_id
    assert len(core.entries) == 2
    assert not blank.data["server_ws_url"]
    assert old.options == {"entity_mirror_enabled": False}
    assert old.data["allowed_service_domains"] == ["light", "tts"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["denied", "wrong-server", "wrong-connection", "wrong-url", "oversized"])
async def test_failed_oauth_does_not_consume_placeholder_or_modify_existing_entry(core, failure):
    core.existing("existing", data(server_id="server-a", connection_id="account-a"))
    await core.placeholder()
    core.wire.allow(URL_A, TOKEN_B, ident="account-b")
    core.wire.redeem(token=TOKEN_B, ident="account-b")
    if failure == "denied":
        core.wire.redeem(status=403)
    elif failure == "wrong-server":
        core.wire.redeem(token=TOKEN_B, server="different-server", ident="account-b")
    elif failure == "wrong-connection":
        core.wire.redeem(token=TOKEN_B, ident="different-account")
    elif failure == "wrong-url":
        core.wire.redeem(url=URL_B, token=TOKEN_B, ident="account-b")
    elif failure == "oversized":
        core.wire.redeem(raw=b"x" * 32769)
    before = core.snapshot()
    with pytest.raises(ValueError):
        await core.pair()
    assert core.snapshot() == before
    assert all(response.closed for response in core.wire.responses)
    assert all(socket.closed for socket in core.wire.sockets)
    assert not core.hass.config_entries.flow.async_progress()


@pytest.mark.asyncio
async def test_pairing_is_admin_only_before_redemption(core):
    client = PairClient(admin=False)
    with pytest.raises(Unauthorized):
        pairing.pair(core.hass, client, {"id": 7, "type": "fitness_bridge/pair",
                     "fitness_url": "https://fitness-a.example.test", "ticket": TICKET})
    client.future.cancel()
    assert not core.wire.posts and not core.wire.sockets and not core.entries


@pytest.mark.asyncio
async def test_import_identity_change_is_rejected_without_new_entry(core):
    core.existing("existing", data(server_id="server-a", connection_id="account-a"))
    core.wire.allow(URL_A, TOKEN_B, server="unexpected-server", ident="account-b")
    before = core.snapshot()
    result = await core.hass.config_entries.flow.async_init(DOMAIN, context={"source": "import"},
        data=data(URL_A, TOKEN_B, server_id="server-a", connection_id="account-b"))
    assert result["type"] == "abort" and result["reason"] == "cannot_connect"
    assert core.snapshot() == before


def test_legacy_unique_ids_do_not_expose_address_or_credential():
    first = connection.connection_unique_id(data())
    assert first.startswith("legacy:")
    assert TOKEN_A not in first and "fitness-a" not in first
    assert first != connection.connection_unique_id(data(URL_A, TOKEN_B))
    assert first != connection.connection_unique_id(data(URL_B, TOKEN_A))


@pytest.mark.asyncio
async def test_real_core_migration_preserves_legacy_credentials_options_and_other_entries(core):
    original = data()
    original["legacy_custom_setting"] = {"keep": [1, 2]}
    entry = core.existing("old-v1", original, version=1, unique_id="legacy-fixed",
                          options={"allowed_service_domains": ["tts"], "entity_mirror_enabled": False})
    other = core.existing("other", data(URL_B, TOKEN_B), version=1, unique_id="other-fixed")
    before = core.snapshot()
    assert await entry.async_migrate(core.hass)
    assert entry.version == config_flow.FitnessBridgeConfigFlow.VERSION
    assert dict(entry.data) == before[entry.entry_id]["data"]
    assert dict(entry.options) == before[entry.entry_id]["options"]
    assert entry.unique_id == "legacy-fixed"
    assert core.snapshot()[other.entry_id] == before[other.entry_id]
    assert not core.wire.sockets and not core.wire.posts


@pytest.mark.asyncio
async def test_real_core_rejects_future_entry_version_without_mutation(core):
    entry = core.existing("future", data(), version=config_flow.FitnessBridgeConfigFlow.VERSION + 1)
    before = core.snapshot()
    assert not await entry.async_migrate(core.hass)
    assert core.snapshot() == before


@pytest.mark.asyncio
async def test_runtime_rejects_boolean_protocol_before_identity_or_profile_poll(core, monkeypatch):
    bridge = client_module.FitnessBridgeClient(core.hass, url=URL_A, token=TOKEN_A)
    core.wire.replies[URL_A, TOKEN_A] = hello(protocol=True, profile_controls=True)
    core.wire.on_exit = bridge._stop.set
    monkeypatch.setattr(client_module, "async_get_clientsession", lambda hass: core.wire)
    await asyncio.wait_for(bridge._run(), 3)
    assert bridge.server_id == "" and bridge.connection_id == ""
    assert not bridge.control_profiles and not bridge.mirror_entities()
    assert not core.entries
    assert core.wire.sockets[0].closed
    assert len(core.wire.sockets[0].messages) == 1
    assert core.wire.sockets[0].messages[0]["type"] == "bridge/hello"
