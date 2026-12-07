"""Optional Home Assistant bridge for standalone Fitness Server."""
from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.instance_id import async_get as async_get_instance_id

from .client import FitnessBridgeClient
from .pairing import register_pairing
from .publication import publications
from .const import (
    CONF_ALLOWED_SERVICE_DOMAINS,
    CONF_BRIDGE_TOKEN,
    CONF_ENTITY_MIRROR_ENABLED,
    CONF_SERVER_WS_URL,
    DEFAULT_ALLOWED_SERVICE_DOMAINS,
    DEFAULT_ENTITY_MIRROR_ENABLED,
    DOMAIN,
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BUTTON]
_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the local pairing surface used by the config entry flow."""
    register_pairing(hass)
    return True


def _client_from_entry(hass: HomeAssistant, entry: ConfigEntry) -> FitnessBridgeClient:
    def authenticated_identity(server_id, connection_id):
        if entry.data.get("server_id") == server_id and entry.data.get("connection_id") == connection_id:
            return False
        for existing in hass.config_entries.async_entries(DOMAIN):
            if (existing.entry_id != entry.entry_id and existing.data.get("server_id") == server_id
                    and existing.data.get("connection_id") == connection_id):
                entry.runtime_data._stop.set()
                raise RuntimeError("This Fitness connection is already configured")
        hass.config_entries.async_update_entry(entry,
            unique_id=f"{server_id}:{connection_id}",
            data={**entry.data, "server_id": server_id, "connection_id": connection_id})
        return True

    raw_domains = entry.options.get(
        CONF_ALLOWED_SERVICE_DOMAINS,
        entry.data.get(CONF_ALLOWED_SERVICE_DOMAINS, list(DEFAULT_ALLOWED_SERVICE_DOMAINS)),
    )
    domains = {
        str(value).strip().lower()
        for value in (raw_domains if isinstance(raw_domains, list) else DEFAULT_ALLOWED_SERVICE_DOMAINS)
        if str(value).strip()
    }
    return FitnessBridgeClient(
        hass,
        url=str(entry.data.get(CONF_SERVER_WS_URL) or ""),
        token=str(entry.data.get(CONF_BRIDGE_TOKEN) or ""),
        server_id=str(entry.data.get("server_id") or ""),
        connection_id=str(entry.data.get("connection_id") or ""),
        identity_callback=authenticated_identity,
        allowed_service_domains=domains,
        entity_mirror_enabled=bool(
            entry.options.get(
                CONF_ENTITY_MIRROR_ENABLED,
                entry.data.get(CONF_ENTITY_MIRROR_ENABLED, DEFAULT_ENTITY_MIRROR_ENABLED),
            )
        ),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one outbound bridge connection.

    Fitness Server remains authoritative. Loading this config entry must not
    require Fitness Server to be reachable: the client reconnects in the
    background and mirrored entities simply remain unavailable meanwhile.
    """
    client = _client_from_entry(hass, entry)
    client.instance_id = await async_get_instance_id(hass)
    entry.runtime_data = client
    pool = publications(hass)
    pool.register(entry, client)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    try:
        register_pairing(hass)
        await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
        if entry.data.get(CONF_SERVER_WS_URL):
            await client.async_start()
    except BaseException:
        async def cleanup():
            try:
                await client.async_stop()
            finally:
                try:
                    await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
                finally:
                    pool.unregister(entry.entry_id)
        cleanup_task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            await cleanup_task
        except Exception:
            _LOGGER.exception("Failed to clean up partial Fitness bridge setup")
        raise
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Keep old bridge credentials/options while enabling the version-2 flow."""
    if entry.version > 2:
        return False
    if entry.version < 2:
        hass.config_entries.async_update_entry(entry, version=2, minor_version=1)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload bridge platforms, then stop the outbound bridge client."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
    if not unload_ok:
        return False
    client = getattr(entry, "runtime_data", None)
    if client is not None:
        await client.async_stop()
    publications(hass).unregister(entry.entry_id)
    return True
