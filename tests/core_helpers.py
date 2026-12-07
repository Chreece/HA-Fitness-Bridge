"""Minimal isolated Core setup for real registry/platform/flow tests.

No integrations, network listeners, outbound connections or hardware discovery
are started. Call close_hass() in finally after unloading test-owned platforms.
"""
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers import entity, entity_registry as er, frame, issue_registry as ir, translation


async def create_hass(config_dir):
    hass = HomeAssistant(str(config_dir))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    loader.async_setup(hass)
    frame.async_setup(hass)
    entity.async_setup(hass)
    translation.async_setup(hass)
    dr.async_setup(hass)
    await hass.config_entries.async_initialize()
    await ar.async_load(hass, load_empty=True)
    await ir.async_load(hass, load_empty=True)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    return hass


async def close_hass(hass):
    await hass.async_stop(force=True)
    await hass.async_block_till_done()
