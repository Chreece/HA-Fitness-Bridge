"""Production HA client against production Fitness HTTP/WebSocket endpoints.

Manual optional test; no CI dependency or production install change is required.
From HA-Fitness-Bridge, with the current Fitness checkout alongside it:

python3.14 -m venv /tmp/fitness-wire-env
/tmp/fitness-wire-env/bin/python -m pip install homeassistant==2026.12.0 pytest==9.2.0 pytest-asyncio==1.5.0
PYTHONPATH=.:../Fitness/src /tmp/fitness-wire-env/bin/python -m pytest -q tests/test_fitness_wire.py

Verified with Python 3.14.10 and Core's aiohttp 3.14.5, cryptography 50.0.2 and
Pillow 13.0.0. Import Fitness source through PYTHONPATH; do not install its package
into this Core environment because the two products have different dependency
pins. Fitness's own server tests separately cover its supported runtime pins.

This uses real Core session/registries and a loopback Fitness application. Only
unrelated Fitness brand images and mDNS resolver bootstrap are omitted. No transport,
snapshot, permission, workout-control or client-polling behavior is replaced.
It does not bootstrap HA's HTTP server, entity platforms or physical devices.
"""
from __future__ import annotations

import asyncio

from aiohttp import ClientSession, CookieJar, ThreadedResolver, WSMsgType, web
import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("fitness_server")

from custom_components.fitness_bridge.client import FitnessBridgeClient
from custom_components.fitness_bridge.connection import validate_connection
from core_helpers import create_hass, close_hass
from fitness_server.api import APP_ACCOUNTS, APP_ACCESS, APP_BRIDGE, APP_PROFILES
from fitness_server.app import create_app
from fitness_server.settings import Settings

PASSWORD = "Fitness-Wire-Test!978562"


class LoopbackResolver(ThreadedResolver):
    async def real_close(self):
        # Core owns the resolver and calls its explicit shutdown method.
        await super().close()


async def login(client, base, username):
    response = await client.post(base + "/fitness-auth/login", data={
        "username": username, "password": PASSWORD, "language": "en"}, allow_redirects=False)
    assert response.status == 302, await response.text()
    response = await client.get(base + "/fitness-auth/session")
    assert response.status == 200
    return await response.json()


async def change(client, base, session, path, body):
    response = await client.post(base + "/fitness-auth/ha/" + path, json=body,
        headers={"X-Fitness-CSRF": session["csrf"]}, allow_redirects=False)
    assert response.status == 200, await response.text()
    return await response.json()


async def eventually(event, condition):
    async with asyncio.timeout(8):
        while not condition():
            event.clear()
            if condition():
                break
            await event.wait()


@pytest.mark.asyncio
async def test_real_shared_and_personal_clients_enforce_and_refresh_permissions(tmp_path, monkeypatch):
    def directory(_brand, destination):
        destination.mkdir(parents=True, exist_ok=True)
        return destination
    monkeypatch.setattr("fitness_server.app.ensure_generated_trainer_assets", directory)
    monkeypatch.setattr("fitness_server.app.portrait_directory", directory)
    # A numeric loopback URL needs no discovery. Keep Core's actual shared
    # ClientSession/TCPConnector, using a real resolver without starting mDNS.
    monkeypatch.setattr("homeassistant.helpers.aiohttp_client._async_make_resolver", lambda hass: LoopbackResolver())
    app = create_app(Settings(host="127.0.0.1", data_dir=tmp_path / "fitness"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    hass = await create_hass(tmp_path / "ha")
    clients = []
    try:
        profile = await app[APP_PROFILES].create(name="Runner")
        other = await app[APP_PROFILES].create(name="Metrics only")
        pid, other_pid = profile["profile_id"], other["profile_id"]
        await app[APP_ACCOUNTS].create(username="wire_owner", password=PASSWORD, role="admin")
        owner = await app[APP_ACCOUNTS].create(username="wire_runner", password=PASSWORD, profile_id=pid)
        await app[APP_ACCOUNTS].create(username="wire_other", password=PASSWORD, profile_id=other_pid)
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as admin, ClientSession(cookie_jar=CookieJar(unsafe=True)) as user:
            ai = await login(admin, base, "wire_owner")
            ui = await login(user, base, "wire_runner")
            ticket = await change(admin, base, ai, "pair", {
                "ha_url": "http://ha-wire.local:8123", "fitness_url": base, "label": "Wire HA"})
            response = await admin.post(base + "/fitness-auth/ha/redeem", json={"ticket": ticket["ticket"]})
            assert response.status == 200
            shared_credential = await response.json()
            policy = (await (await admin.get(base + "/fitness-auth/ha/admin")).json())["policy"]
            policy["access"]["enabled"] = True
            await change(admin, base, ai, "admin", {
                **policy, "selected_connection_id": shared_credential["connection_id"]})
            await change(admin, base, ai, "permissions", {"account_id": owner["account_id"], "permitted": True})
            personal_credential = await change(user, base, ui, "profile", {
                "pair": True, "label": "Personal HA", "metrics": True, "controls": False, "shared_controls": True})
            for profile_id in (pid, other_pid):
                await app[APP_ACCESS].save_entity_privacy(profile_id, {
                    "publish_to_home_assistant": True, "publish_personal_metrics": True})

            shared = FitnessBridgeClient(hass, url=shared_credential["server_ws_url"],
                token=shared_credential["bridge_token"], allowed_service_domains={"light"})
            personal = FitnessBridgeClient(hass,
                url=base.replace("http:", "ws:") + personal_credential["path"],
                token=personal_credential["token"], allowed_service_domains={"light"})
            changed, observations = asyncio.Event(), []
            for name, client in (("shared", shared), ("personal", personal)):
                def observe(name=name, client=client):
                    observations.append((name, client.profile_snapshot_received,
                        set(client.mirror_entities()), set(client.control_profiles)))
                    changed.set()
                client.add_mirror_listener(observe)
                clients.append(client)
                await client.async_start()
            await eventually(changed, lambda: shared.profile_snapshot_received and personal.profile_snapshot_received)
            assert shared.server_id == personal.server_id == shared_credential["server_id"] == personal_credential["server_id"]
            assert shared.connection_id == shared_credential["connection_id"]
            assert personal.connection_id == personal_credential["connection_id"]
            assert shared.connection_id != personal.connection_id
            assert set(shared.profile_names) == {pid, other_pid}
            assert set(shared.control_profiles) == {pid}
            assert {row["profile_id"] for row in shared.mirror_entities().values()} == {pid, other_pid}
            assert set(personal.profile_names) == {pid}
            assert personal.control_profiles == {}
            assert {row["profile_id"] for row in personal.mirror_entities().values()} == {pid}

            # The actual HA manual-flow validation uses the real probe protocol,
            # preserving both already-running production clients and their IDs.
            shared_socket, personal_socket = shared._ws, personal._ws
            for client in (shared, personal):
                for protocol in (True, "1"):
                    async with admin.ws_connect(client.url) as invalid:
                        await invalid.send_json({"type": "bridge/hello", "protocol": protocol, "token": client.token})
                        rejected = await invalid.receive(timeout=3)
                        assert rejected.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
                validated = await validate_connection(hass, {
                    "server_ws_url": client.url, "bridge_token": client.token})
                assert validated["server_id"] == client.server_id
                assert validated["connection_id"] == client.connection_id
            assert shared._ws is shared_socket and not shared_socket.closed
            assert personal._ws is personal_socket and not personal_socket.closed
            assert len(app[APP_BRIDGE]._peers) == 1
            assert await shared._fitness_request("fitness/control", profile=pid, action="force_start") == {}
            assert await shared._fitness_request("fitness/control", profile=pid, action="pause") == {}
            with pytest.raises(RuntimeError, match="controls disabled"):
                await personal._fitness_request("fitness/control", profile=pid, action="pause")
            with pytest.raises(RuntimeError, match="controls disabled"):
                await shared._fitness_request("fitness/control", profile=other_pid, action="pause")

            start = len(observations)
            await change(user, base, ui, "profile", {"connection_id": personal.connection_id,
                "metrics": False, "controls": True})
            await eventually(changed, lambda: personal.profile_snapshot_received
                and set(personal.control_profiles) == {pid} and not personal.mirror_entities())
            assert any(name == "personal" and not ready and not entities and not controls
                       for name, ready, entities, controls in observations[start:])
            assert await personal._fitness_request("fitness/control", profile=pid, action="resume") == {}

            await change(user, base, ui, "profile", {"shared_controls": False})
            await eventually(changed, lambda: shared.profile_snapshot_received and not shared.control_profiles
                and {row["profile_id"] for row in shared.mirror_entities().values()} == {pid, other_pid})
            with pytest.raises(RuntimeError, match="controls disabled"):
                await shared._fitness_request("fitness/control", profile=pid, action="pause")
            await app[APP_ACCESS].save_entity_privacy(pid, {"publish_to_home_assistant": False})
            await eventually(changed, lambda: shared.profile_snapshot_received and set(shared.profile_names) == {other_pid}
                and {row["profile_id"] for row in shared.mirror_entities().values()} == {other_pid})
            # Exact personal revocation closes that connection and removes its
            # current control surface; shared authorization survives its refresh.
            assert await personal._fitness_request("fitness/control", profile=pid, action="discard") == {}
            await change(user, base, ui, "profile", {"connection_id": personal.connection_id, "disconnect": True})
            await eventually(changed, lambda: not personal.connected and not personal.control_profiles and not personal.mirror_entities())
            assert shared.connected
            await eventually(changed, lambda: shared.profile_snapshot_received
                and {row["profile_id"] for row in shared.mirror_entities().values()} == {other_pid})
            assert {row["profile_id"] for row in shared.mirror_entities().values()} == {other_pid}
    finally:
        try:
            for client in reversed(clients):
                await client.async_stop()
        finally:
            await close_hass(hass)
            await runner.cleanup()
