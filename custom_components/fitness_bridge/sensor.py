"""Read-only Fitness Server sensor mirror for Home Assistant."""
from __future__ import annotations

from typing import Any
from .publication import publications, profile_device, sensor_identity

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback



def _native_value(value: Any) -> str | int | float | None:
    raw = str(value if value not in (None, "") else STATE_UNKNOWN)
    if raw in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return raw
    if number.is_integer() and len(raw) < 18:
        return int(number)
    return number


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    pool = publications(hass)
    known: dict[tuple[str, str], FitnessMirrorSensor] = {}

    @callback
    def refresh() -> None:
        rows = pool.sensors(entry.entry_id)
        new_ids = sorted(set(rows) - set(known))
        if new_ids:
            entities = []
            for server_id, remote_id in new_ids:
                row = rows[server_id, remote_id]
                unique_id = sensor_identity(server_id, row["profile_id"], remote_id)
                pool.prepare_entity(entry.entry_id, server_id, row["profile_id"], "sensor", unique_id,
                    [f"{entry.entry_id}:fitness_server:{remote_id}", f"fitness_server:{remote_id}"])
                entity = FitnessMirrorSensor(pool, server_id, remote_id, row)
                known[server_id, remote_id] = entity
                entities.append(entity)
            async_add_entities(entities)
        for entity in tuple(known.values()):
            entity.async_refresh_from_client()

    entry.async_on_unload(pool.listen(entry.entry_id, "sensor", refresh))
    pool.refresh()


class FitnessMirrorSensor(SensorEntity):
    """One read-only state whose source of truth remains Fitness Server."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, pool, server_id: str, remote_entity_id: str, row: dict) -> None:
        self.pool = pool
        self.server_id = server_id
        self.remote_entity_id = str(remote_entity_id)
        pid = row["profile_id"]
        self._attr_device_info = profile_device(server_id, pid, row["attributes"].get("fitness_profile_name") or pid)
        self._attr_suggested_object_id = self.remote_entity_id.split(".", 1)[-1]
        self._attr_unique_id = sensor_identity(server_id, pid, self.remote_entity_id)

    def _row(self) -> dict[str, Any] | None:
        return self.pool.row(self.server_id, self.remote_entity_id)

    @property
    def available(self) -> bool:
        row = self._row()
        return bool(row is not None and str(row.get("state") or "") != STATE_UNAVAILABLE)

    @property
    def name(self) -> str:
        row = self._row() or {}
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        return str(attrs.get("friendly_name") or self.remote_entity_id.split(".", 1)[-1].replace("_", " ").title())[:256]

    @property
    def native_value(self) -> str | int | float | None:
        row = self._row()
        return _native_value(row.get("state")) if row else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        row = self._row() or {}
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        value = str(attrs.get("unit_of_measurement") or "").strip()
        return value[:64] or None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._row() or {}
        attrs = dict(row.get("attributes") or {}) if isinstance(row.get("attributes"), dict) else {}
        attrs.pop("friendly_name", None)
        attrs.pop("unit_of_measurement", None)
        return attrs

    @callback
    def async_refresh_from_client(self) -> None:
        if getattr(self, "hass", None) is not None:
            self.async_write_ha_state()
