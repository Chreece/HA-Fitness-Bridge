"""Atomic publication, session ownership and immediate withdrawal contracts."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")
from custom_components.fitness_bridge.client import FitnessBridgeClient

PID = "a" * 32
SERVER = "1" * 32
EID = f"sensor.fitness_{PID}_heart_rate"


def client():
    value = FitnessBridgeClient(SimpleNamespace(), url="ws://127.0.0.1/bridge",
        token="fixture" * 8, server_id=SERVER, connection_id="route-a")
    value._ws = SimpleNamespace(closed=False, send_json=AsyncMock())
    return value


def snapshot(*, state="72", controls=True):
    return {"server_id": SERVER, "connection_id": "route-a", "profiles": {
        PID: {"name": "Runner", "controls": controls, "entities": [
            {"entity_id": EID, "state": state, "attributes": {"private_measurement": state}}
        ]}}}


def test_snapshot_is_complete_atomic_and_scoped_to_authenticated_connection():
    value = client()
    value._apply_profiles(snapshot())
    before = value.mirror_entities()
    for malformed in (None, [], "invalid"):
        with pytest.raises(ValueError, match="Invalid Fitness profile snapshot"):
            value._apply_profiles(malformed)
        assert value.mirror_entities() == before
    for changed in ({"server_id": "other"}, {"connection_id": "other"}):
        with pytest.raises(ValueError, match="another connection"):
            value._apply_profiles({**snapshot(), **changed})
        assert value.mirror_entities() == before
    invalid = snapshot(state="98")
    invalid["profiles"][PID]["entities"].append({"entity_id": "sensor.foreign", "state": "secret"})
    with pytest.raises(ValueError, match="invalid mirrored entity"):
        value._apply_profiles(invalid)
    assert value.mirror_entities() == before
    value._apply_profiles({**snapshot(), "profiles": {}})
    assert value.mirror_entities() == {} and value.control_profiles == {}
    assert value.profile_snapshot_received


def test_permission_event_invalidates_values_before_refresh_can_complete():
    value = client()
    value._apply_profiles(snapshot())
    observed = []
    value.add_mirror_listener(lambda: observed.append((value.mirror_entities(), dict(value.control_profiles))))
    value._invalidate_profiles()
    assert observed == [({}, {})]
    assert not value.profile_snapshot_received and not value.profile_names


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawal", ["permission", "clear"])
async def test_late_snapshot_cannot_restore_values_after_permission_invalidation(withdrawal):
    value = client()
    first = asyncio.get_running_loop().create_future()
    started = asyncio.Event()
    applied = asyncio.Event()
    count = 0
    async def request(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            started.set()
            return await first
        return {**snapshot(), "profiles": {}}
    value._fitness_request = request
    value.add_mirror_listener(lambda: applied.set() if value.profile_snapshot_received else None)
    poll = asyncio.create_task(value._poll_profiles(value._ws))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if withdrawal == "clear":
            await value._handle_request({"id": "clear", "operation": "entities/clear", "server_id": SERVER,
                "profile_id": PID}, ws=value._ws)
        else:
            value._invalidate_profiles()
            value._profile_refresh.set()
        first.set_result(snapshot())
        await asyncio.wait_for(applied.wait(), 1)
        assert count == 2 and value.mirror_entities() == {} and value.control_profiles == {}
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_old_socket_cannot_publish_or_receive_a_new_session_response():
    value = client()
    old = value._ws
    new = SimpleNamespace(closed=False, send_json=AsyncMock())
    value._ws = new
    request = {"type": "bridge/request", "id": "old", "operation": "entities/publish",
               "server_id": SERVER, "profile_id": PID, "entities": snapshot()["profiles"][PID]["entities"]}
    await value._handle_request(request, ws=old)
    assert value.mirror_entities() == {}
    old.send_json.assert_not_awaited()
    new.send_json.assert_not_awaited()
    await value._send_json({"id": "old-result"}, ws=old)
    new.send_json.assert_not_awaited()
    await value._handle_request({**request, "server_id": "another-server"}, ws=new)
    assert new.send_json.call_args.args[0]["success"] is False
    assert value.mirror_entities() == {}


def test_reconnect_cannot_rebind_saved_server_or_connection_identity():
    value = client()
    for identity in ({"server_id": "other", "connection_id": "route-a"},
                     {"server_id": SERVER, "connection_id": "other"}, {}):
        with pytest.raises(RuntimeError, match="identity changed"):
            value._accept_identity(identity)
    assert value.server_id == SERVER and value.connection_id == "route-a"


@pytest.mark.asyncio
async def test_delayed_push_cannot_restore_revoked_health_values():
    value = client()
    value._apply_profiles(snapshot())
    value._invalidate_profiles()
    value._apply_profiles({**snapshot(), "profiles": {}})
    await value._handle_request({"id": "delayed", "operation": "entities/publish", "server_id": SERVER,
        "profile_id": PID, "entities": snapshot()["profiles"][PID]["entities"]}, ws=value._ws)
    assert value.mirror_entities() == {} and value.control_profiles == {}
    assert value._profile_refresh.is_set()
    assert value._ws.send_json.call_args.args[0]["result"]["refresh_requested"]


def test_legacy_shared_pushes_and_personal_snapshot_remain_compatible():
    value = FitnessBridgeClient(SimpleNamespace(), url="ws://127.0.0.1/bridge", token="fixture" * 8)
    value._publish_mirror(PID, snapshot()["profiles"][PID]["entities"], replace=True)
    value._apply_profiles({"profiles": {PID: {"name": "Runner", "controls": True}}})
    assert value.mirror_entities()[EID]["state"] == "72"
    value._apply_profiles({"profiles": snapshot()["profiles"]})
    value._apply_profiles({"profiles": {}})
    assert value.mirror_entities() == {} and value.control_profiles == {}
