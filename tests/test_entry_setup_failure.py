"""Real-Core partial-platform setup cleanup, including task cancellation.

Core EntityComponent and EntityPlatform retain their actual ownership maps and
unload behavior. The fixture replaces only integration discovery/HTTP startup.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio

pytest.importorskip("homeassistant")

from homeassistant import config_entries
from homeassistant.const import Platform
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM

from custom_components import fitness_bridge as integration
from custom_components.fitness_bridge import button, sensor
from custom_components.fitness_bridge.const import DOMAIN
from custom_components.fitness_bridge.publication import publications
from core_helpers import create_hass, close_hass
from test_multi_server_publication import CoreHarness


@pytest_asyncio.fixture
async def setup_core(tmp_path, monkeypatch):
    hass = await create_hass(tmp_path)
    harness = CoreHarness(hass)
    components = {domain: EntityComponent(logging.getLogger(__name__), domain, hass)
                  for domain in ("sensor", "button")}

    async def forward(entry, domains):
        for domain in domains:
            component = components[str(domain)]
            # Same ownership check as Core EntityComponent.async_setup_entry;
            # skip only the unrelated integration-discovery/bootstrap layer.
            if entry.entry_id in component._platforms:
                raise ValueError("Config entry platform already set up")
            module = {"sensor": sensor, "button": button}[str(domain)]
            platform = component._async_init_entity_platform(entry.entry_id, DOMAIN, module)
            assert await platform.async_setup_entry(entry)

    async def unload(entry, domains):
        for domain in domains:
            await components[str(domain)].async_unload_entry(entry)
        return True

    monkeypatch.setattr(integration, "register_pairing", lambda hass: None)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
    entry = harness.create_entry("partial-route", state=config_entries.ConfigEntryState.LOADED)
    context = SimpleNamespace(hass=hass, entry=entry, components=components, forward=forward)
    try:
        yield context
    finally:
        if entry.entry_id in publications(hass).entries:
            await integration.async_unload_entry(hass, entry)
        await entry._async_process_on_unload(hass)
        for component in components.values():
            await component._async_reset()
        await close_hass(hass)


async def assert_clean_and_retry(context, monkeypatch):
    hass, entry = context.hass, context.entry
    # This is the cleanup Core performs after async_setup_entry raises.
    await entry._async_process_on_unload(hass)
    await hass.async_block_till_done()
    pool = publications(hass)
    assert entry.entry_id not in pool.entries
    assert entry.entry_id not in pool._subscriptions
    assert not any(key[0] == entry.entry_id for key in pool.listeners)
    assert not hass.data[DATA_ENTITY_PLATFORM].get(DOMAIN)
    assert all(entry.entry_id not in component._platforms for component in context.components.values())
    assert entry.runtime_data._stop.is_set()
    assert entry.runtime_data._task is None
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", context.forward)
    assert await integration.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert all(entry.entry_id in component._platforms for component in context.components.values())
    assert len(hass.data[DATA_ENTITY_PLATFORM][DOMAIN]) == 2
    assert pool.entries[entry.entry_id][1] is entry.runtime_data


@pytest.mark.asyncio
async def test_partial_platform_failure_unloads_core_platform_and_allows_retry(setup_core, monkeypatch):
    async def fail_after_sensor(entry, domains):
        await setup_core.forward(entry, [Platform.SENSOR])
        assert entry.entry_id in setup_core.components["sensor"]._platforms
        raise RuntimeError("button platform preparation failed")

    monkeypatch.setattr(setup_core.hass.config_entries, "async_forward_entry_setups", fail_after_sensor)
    with pytest.raises(RuntimeError, match="button platform preparation failed"):
        await integration.async_setup_entry(setup_core.hass, setup_core.entry)
    await assert_clean_and_retry(setup_core, monkeypatch)


@pytest.mark.asyncio
async def test_cancelled_setup_unloads_core_platform_and_allows_retry(setup_core, monkeypatch):
    sensor_ready = asyncio.Event()
    blocked = asyncio.Event()

    async def cancel_after_sensor(entry, domains):
        await setup_core.forward(entry, [Platform.SENSOR])
        sensor_ready.set()
        await blocked.wait()

    monkeypatch.setattr(setup_core.hass.config_entries, "async_forward_entry_setups", cancel_after_sensor)
    task = asyncio.create_task(integration.async_setup_entry(setup_core.hass, setup_core.entry))
    await asyncio.wait_for(sensor_ready.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    await assert_clean_and_retry(setup_core, monkeypatch)
