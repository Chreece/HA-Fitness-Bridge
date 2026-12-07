"""Stable Fitness identities and fail-closed control routing."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")
from custom_components.fitness_bridge.button import WorkoutButton
from custom_components.fitness_bridge.sensor import FitnessMirrorSensor
from custom_components.fitness_bridge.publication import profile_device
from homeassistant.exceptions import HomeAssistantError


def test_sensors_and_controls_share_server_profile_device():
    pid = "a" * 32
    eid = f"sensor.fitness_{pid}_heart_rate"
    row = {"profile_id": pid, "state": "55", "attributes": {"fitness_profile_name": "Runner"}}
    client = SimpleNamespace(_fitness_request=AsyncMock())
    pool = SimpleNamespace(row=lambda server, remote: row, control_source=lambda server, profile: client)
    sensor = FitnessMirrorSensor(pool, "server-a", eid, row)
    button = WorkoutButton(pool, "server-a", pid, "Runner", "discard")
    assert button._attr_device_info == sensor._attr_device_info
    assert sensor._attr_device_info["identifiers"] == {("fitness_bridge", "server-a:profile:" + pid)}
    assert profile_device("server-b", pid, "Runner")["identifiers"] != sensor._attr_device_info["identifiers"]
    assert profile_device("server-a", "b" * 32, "Runner")["identifiers"] != sensor._attr_device_info["identifiers"]
    asyncio.run(button.async_press())
    client._fitness_request.assert_awaited_once_with("fitness/control", profile=pid, action="discard")
    pool.control_source = lambda server, profile: None
    assert not button.available
    with pytest.raises(HomeAssistantError, match="no longer permitted"):
        asyncio.run(button.async_press())
    assert client._fitness_request.await_count == 1
