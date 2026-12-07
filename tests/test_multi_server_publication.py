"""Publication contracts against real Home Assistant Core registries/platforms.

Run with Home Assistant Core 2026.12 and pytest-asyncio installed. The fixture
uses a temporary HA configuration and real EntityPlatform setup/removal. Only
the top-level platform dispatcher and pairing HTTP registration are replaced,
so these tests never start an HTTP server, connect a socket or access hardware.
They cover publication/lifecycle, not network pairing or a full HA bootstrap.
"""
from datetime import timedelta
import logging
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

pytest.importorskip("homeassistant")

from homeassistant import config_entries
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform

from custom_components import fitness_bridge as integration
from custom_components.fitness_bridge import button, sensor
from custom_components.fitness_bridge.const import DOMAIN
from custom_components.fitness_bridge.publication import control_identity, publications, sensor_identity
from core_helpers import create_hass, close_hass


PROFILE = "a" * 32
SERVER = "1" * 32
OTHER_SERVER = "2" * 32


class LocalSocket:
    closed = False

    async def close(self):
        self.closed = True


def profile(name="Runner", *, metrics=None, controls=False):
    return {"name": name, "controls": controls, "entities": [
        {"entity_id": f"sensor.fitness_{PROFILE}_{metric}", "state": str(value),
         "attributes": {"friendly_name": metric.replace("_", " "),
                        "private_health_note": "authorized health metadata"}}
        for metric, value in (metrics or {}).items()
    ]}


class CoreHarness:
    def __init__(self, hass):
        self.hass = hass
        self.platforms = {}
        self.entries = {}

    async def forward(self, entry, domains):
        for domain in domains:
            module = {"sensor": sensor, "button": button}[domain]
            platform = EntityPlatform(hass=self.hass, logger=logging.getLogger(__name__),
                domain=str(domain), platform_name=DOMAIN, platform=module,
                scan_interval=timedelta(seconds=30), entity_namespace=None)
            platform.async_prepare()
            self.platforms[entry.entry_id, str(domain)] = platform
            assert await platform.async_setup_entry(entry)

    async def unload_platforms(self, entry, domains):
        for domain in domains:
            platform = self.platforms.pop((entry.entry_id, str(domain)), None)
            if platform is not None:
                await platform.async_destroy()
        return True

    def create_entry(self, entry_id, server=SERVER, *, state=config_entries.ConfigEntryState.NOT_LOADED):
        entry = config_entries.ConfigEntry(
            domain=DOMAIN, title=entry_id, entry_id=entry_id, version=1, minor_version=1,
            source=config_entries.SOURCE_USER, unique_id=f"{server}:{entry_id}",
            data={"server_id": server, "connection_id": entry_id,
                  "server_ws_url": "", "bridge_token": "fixture-not-a-credential"},
            options={}, discovery_keys=MappingProxyType({}), subentries_data=[],
            state=state)
        # Core's actual indexed entry store, without bootstrapping unrelated
        # HTTP, discovery and Bluetooth components for this isolated fixture.
        self.hass.config_entries._entries[entry_id] = entry
        return entry

    async def connect(self, entry_id, server=SERVER, *, rows=None):
        entry = self.create_entry(entry_id, server, state=config_entries.ConfigEntryState.LOADED)
        self.entries[entry_id] = entry
        assert await integration.async_setup_entry(self.hass, entry)
        entry.runtime_data._ws = LocalSocket()
        entry.runtime_data._fitness_request = AsyncMock(return_value={"ok": True})
        await self.snapshot(entry, rows or {})
        return entry

    async def snapshot(self, entry, rows):
        client = entry.runtime_data
        client._apply_profiles({"server_id": client.server_id,
                                "connection_id": client.connection_id, "profiles": rows})
        await self.hass.async_block_till_done()

    async def disconnect(self, entry):
        await entry.runtime_data._ws.close()
        entry.runtime_data._invalidate_profiles()
        await self.hass.async_block_till_done()

    async def unload(self, entry, *, remove=False):
        assert await integration.async_unload_entry(self.hass, entry)
        await entry._async_process_on_unload(self.hass)
        self.entries.pop(entry.entry_id, None)
        if remove:
            del self.hass.config_entries._entries[entry.entry_id]
            self.hass.config_entries._async_clean_up(entry)
        await self.hass.async_block_till_done()

    @property
    def devices(self):
        return list(dr.async_get(self.hass).devices)

    @property
    def entities(self):
        return [row for row in er.async_get(self.hass).entities.values() if row.platform == DOMAIN]

    def entity_id(self, server, *, metric=None, action=None):
        domain = "sensor" if metric else "button"
        unique_id = (sensor_identity(server, PROFILE, f"sensor.fitness_{PROFILE}_{metric}")
                     if metric else control_identity(server, PROFILE, action))
        return er.async_get(self.hass).async_get_entity_id(domain, DOMAIN, unique_id)

    def live_entity(self, entity_id):
        return next(platform.entities[entity_id] for platform in self.platforms.values()
                    if entity_id in platform.entities)


@pytest_asyncio.fixture
async def core(tmp_path, monkeypatch):
    hass = await create_hass(tmp_path)
    harness = CoreHarness(hass)
    monkeypatch.setattr(integration, "register_pairing", lambda hass: None)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", harness.forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", harness.unload_platforms)
    try:
        yield harness
    finally:
        for entry in list(harness.entries.values())[::-1]:
            await harness.unload(entry)
        await close_hass(hass)


@pytest.mark.asyncio
async def test_multiple_connections_publish_one_device_metric_and_control_set(core):
    shared = await core.connect("route-a", rows={PROFILE: profile(metrics={"heart_rate": 72})})
    personal = await core.connect("route-b", rows={PROFILE: profile(metrics={"heart_rate": 72}, controls=True)})
    await core.connect("route-c", rows={PROFILE: profile(metrics={"weight": 80}, controls=True)})
    assert len(core.devices) == 1
    assert len(core.entities) == 2 + len(button.ACTIONS)
    assert len({row.unique_id for row in core.entities}) == len(core.entities)
    assert len({row.device_id for row in core.entities}) == 1
    assert {row.config_entry_id for row in core.entities} == {shared.entry_id}
    assert core.hass.states.get(core.entity_id(SERVER, metric="heart_rate")).state == "72"
    assert core.hass.states.get(core.entity_id(SERVER, metric="weight")).state == "80"
    await core.live_entity(core.entity_id(SERVER, action="start")).async_press()
    shared.runtime_data._fitness_request.assert_not_awaited()
    personal.runtime_data._fitness_request.assert_awaited_once_with(
        "fitness/control", profile=PROFILE, action="start")


@pytest.mark.asyncio
async def test_identical_profile_ids_on_different_servers_have_separate_registry_rows(core):
    await core.connect("route-a", SERVER, rows={PROFILE: profile(metrics={"heart_rate": 65}, controls=True)})
    await core.connect("route-b", OTHER_SERVER, rows={PROFILE: profile(metrics={"heart_rate": 93}, controls=True)})
    assert len(core.devices) == 2
    assert len(core.entities) == 2 * (1 + len(button.ACTIONS))
    first = core.entity_id(SERVER, metric="heart_rate")
    second = core.entity_id(OTHER_SERVER, metric="heart_rate")
    assert first != second
    assert core.hass.states.get(first).state == "65"
    assert core.hass.states.get(second).state == "93"
    registry = er.async_get(core.hass)
    assert registry.async_get(first).device_id != registry.async_get(second).device_id


@pytest.mark.asyncio
async def test_revocation_and_disconnect_clear_health_values_and_control_routes(core):
    metrics = await core.connect("route-a", rows={PROFILE: profile(metrics={"heart_rate": 72})})
    controls = await core.connect("route-b", rows={PROFILE: profile(controls=True)})
    sensor_id = core.entity_id(SERVER, metric="heart_rate")
    button_id = core.entity_id(SERVER, action="pause")
    assert core.hass.states.get(sensor_id).attributes["private_health_note"]
    await core.snapshot(metrics, {})
    state = core.hass.states.get(sensor_id)
    assert state.state == STATE_UNAVAILABLE
    assert "private_health_note" not in state.attributes
    assert core.live_entity(button_id).available
    await core.snapshot(controls, {})
    assert not core.live_entity(button_id).available
    with pytest.raises(HomeAssistantError, match="no longer permitted"):
        await core.live_entity(button_id).async_press()
    controls.runtime_data._fitness_request.assert_not_awaited()
    await core.snapshot(metrics, {PROFILE: profile(metrics={"heart_rate": 91}, controls=True)})
    assert core.hass.states.get(sensor_id).state == "91"
    await core.disconnect(metrics)
    assert core.hass.states.get(sensor_id).state == STATE_UNAVAILABLE
    assert "private_health_note" not in core.hass.states.get(sensor_id).attributes
    assert not core.live_entity(button_id).available
    assert not metrics.runtime_data.mirror_entities()
    assert not metrics.runtime_data.control_profiles


@pytest.mark.asyncio
async def test_owner_removal_hands_off_device_entity_ids_and_customization(core):
    first = await core.connect("route-a", rows={PROFILE: profile(metrics={"heart_rate": 72}, controls=True)})
    second = await core.connect("route-b", rows={PROFILE: profile(metrics={"heart_rate": 72}, controls=True)})
    device = core.devices[0]
    area = ar.async_get(core.hass).async_create("Home gym")
    dr.async_get(core.hass).async_update_device(device.id, area_id=area.id, name_by_user="My workout")
    registry = er.async_get(core.hass)
    sensor_id = core.entity_id(SERVER, metric="heart_rate")
    registry.async_update_entity(sensor_id, new_entity_id="sensor.custom_fitness_heart_rate", name="My pulse")
    await core.hass.async_block_till_done()
    before = {row.unique_id: row.entity_id for row in core.entities}
    await core.unload(first, remove=True)
    assert len(core.devices) == 1
    device = dr.async_get(core.hass).async_get(device.id)
    assert device is not None
    assert device.area_id == area.id and device.name_by_user == "My workout"
    assert {row.unique_id: row.entity_id for row in core.entities} == before
    assert {row.config_entry_id for row in core.entities} == {second.entry_id}
    assert registry.async_get("sensor.custom_fitness_heart_rate").name == "My pulse"
    assert core.hass.states.get("sensor.custom_fitness_heart_rate").state == "72"
    assert publications(core.hass).owners[SERVER, PROFILE] == second.entry_id
    await core.live_entity(core.entity_id(SERVER, action="resume")).async_press()
    second.runtime_data._fitness_request.assert_awaited_once_with(
        "fitness/control", profile=PROFILE, action="resume")


@pytest.mark.asyncio
async def test_restart_authentication_order_preserves_persisted_profile_device(core):
    early = await core.connect("route-a")
    late = core.create_entry("route-b")
    devices = dr.async_get(core.hass)
    registry = er.async_get(core.hass)
    # This represents the on-disk registries after an earlier HA session in
    # which route-b owned the profile. Its config entry has not loaded at all;
    # the new route-a socket is the first route to supply an authorized snapshot.
    saved = devices.async_get_or_create(config_entry_id=late.entry_id,
        identifiers={(DOMAIN, f"{SERVER}:profile:{PROFILE}")}, name="Fitness · Runner")
    area = ar.async_get(core.hass).async_create("Saved gym")
    devices.async_update_device(saved.id, area_id=area.id, name_by_user="Saved profile name")
    row = registry.async_get_or_create("sensor", DOMAIN,
        sensor_identity(SERVER, PROFILE, f"sensor.fitness_{PROFILE}_heart_rate"),
        config_entry=late, device_id=saved.id, suggested_object_id="saved_fitness_pulse")
    await core.snapshot(early, {PROFILE: profile(metrics={"heart_rate": 72})})
    assert len(core.devices) == 1
    current = devices.async_get(saved.id)
    assert current is not None
    assert current.area_id == area.id and current.name_by_user == "Saved profile name"
    assert core.entity_id(SERVER, metric="heart_rate") == row.entity_id
    assert registry.async_get(row.entity_id).device_id == saved.id
    assert core.hass.states.get(row.entity_id).state == "72"
