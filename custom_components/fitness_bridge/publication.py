"""One HA device per authenticated Fitness server/profile across connections.

Connections retain independent credentials and permissions. This registry only
combines already-authorized live projections; it never broadens server grants.
One config entry owns both platforms for a profile, including on HA versions
whose device identifiers are scoped to a config entry.
"""
from __future__ import annotations

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


def profile_device(server_id: str, profile_id: str, name: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{server_id}:profile:{profile_id}")},
        name=f"Fitness · {name}", manufacturer="Fitness", model="Fitness user",
    )


def sensor_identity(server_id: str, profile_id: str, remote_id: str) -> str:
    prefix = f"sensor.fitness_{profile_id}_"
    return f"{server_id}:{profile_id}:metric:{remote_id.removeprefix(prefix)}"


def control_identity(server_id: str, profile_id: str, action: str) -> str:
    return f"{server_id}:{profile_id}:control:{action}"


class ProfilePublications:
    def __init__(self, hass):
        self.hass = hass
        self.entries = {}
        self.listeners = {}
        self.owners = {}
        self.names = {}
        self._subscriptions = {}

    def register(self, entry, client):
        self.entries[entry.entry_id] = (entry, client)
        self._subscriptions[entry.entry_id] = client.add_mirror_listener(self.refresh)

    def unregister(self, entry_id):
        unsubscribe = self._subscriptions.pop(entry_id, None)
        if unsubscribe:
            unsubscribe()
        self.entries.pop(entry_id, None)
        for key in list(self.listeners):
            if key[0] == entry_id:
                self.listeners.pop(key, None)
        # Keep the former owner long enough to migrate its registered device
        # and entity IDs to a surviving route after its platforms are unloaded.
        self.refresh()

    def listen(self, entry_id, platform, callback):
        key = (entry_id, platform)
        self.listeners[key] = callback
        def remove():
            self.listeners.pop(key, None)
        return remove

    @staticmethod
    def identity(entry_id, client):
        return getattr(client, "server_id", "") or f"legacy:{entry_id}"

    def _live(self, server_id=None):
        for entry_id, (_entry, client) in sorted(self.entries.items()):
            identity = self.identity(entry_id, client)
            if client.connected and (server_id is None or identity == server_id):
                yield entry_id, identity, client

    def _profiles(self):
        result = {}
        for entry_id, identity, client in self._live():
            rows = client.mirror_entities()
            names = dict(client.control_profiles)
            for row in rows.values():
                pid = row["profile_id"]
                names.setdefault(pid, getattr(client, "profile_names", {}).get(pid)
                                 or row.get("attributes", {}).get("fitness_profile_name") or pid)
            for pid, name in names.items():
                key = (identity, pid)
                result.setdefault(key, []).append(entry_id)
                self.names[key] = str(name)[:256]
        return result

    def _assign_owners(self):
        for key, candidates in self._profiles().items():
            previous = self.owners.get(key)
            if previous in self.entries and self.identity(previous, self.entries[previous][1]) == key[0]:
                continue
            ready = [entry_id for entry_id in candidates
                     if (entry_id, "sensor") in self.listeners and (entry_id, "button") in self.listeners]
            if not ready:
                continue
            owner = sorted(ready)[0]
            self.owners[key] = owner
            self._device(owner, key, previous)

    def _device(self, owner, key, previous=None):
        server_id, pid = key
        devices = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        identifier = (DOMAIN, f"{server_id}:profile:{pid}")
        # Preserve existing device IDs, areas and user names during the upgrade
        # or when the owning connection is removed but another grant remains.
        peers = [entry.entry_id for entry in self.hass.config_entries.async_entries(DOMAIN)
                 if entry.data.get("server_id") == server_id]
        matches = []
        for old_entry in dict.fromkeys([previous, owner, *peers]):
            if not old_entry:
                continue
            for device in dr.async_entries_for_config_entry(devices, old_entry):
                legacy = (DOMAIN, f"{old_entry}:{pid}")
                if identifier not in device.identifiers and legacy not in device.identifiers:
                    continue
                matches.append((old_entry, device))
        # A persisted identity survives arbitrary connection order on restart.
        # Prefer an existing stable device in the new owner (no collision), then
        # another stable device, then a proven legacy device for this server.
        matches.sort(key=lambda pair: (
            not (pair[0] == owner and identifier in pair[1].identifiers),
            identifier not in pair[1].identifiers,
            not bool(pair[1].name_by_user or pair[1].area_id), pair[0], pair[1].id))
        if matches:
            old_entry, device = matches[0]
            kwargs = {"new_identifiers": {identifier}, "via_device_id": None}
            if old_entry != owner:
                kwargs["new_config_entry_id"] = owner
            device = devices.async_update_device(device.id, **kwargs)
            if device:
                for entity in er.async_entries_for_device(entities, device.id):
                    if entity.platform == DOMAIN and entity.config_entry_id != owner:
                        entities.async_update_entity(entity.entity_id, config_entry_id=owner)
        info = profile_device(server_id, pid, self.names.get(key, pid))
        values = info.as_dict() if hasattr(info, "as_dict") else info
        return devices.async_get_or_create(config_entry_id=owner, **values)

    def refresh(self):
        self._assign_owners()
        for callback in tuple(self.listeners.values()):
            callback()

    def sensors(self, owner):
        result = {}
        for _entry_id, identity, client in self._live():
            for remote_id, row in client.mirror_entities().items():
                if self.owners.get((identity, row["profile_id"])) == owner:
                    result.setdefault((identity, remote_id), row)
        return result

    def row(self, server_id, remote_id):
        for _entry_id, _identity, client in self._live(server_id):
            row = client.mirror_entities().get(remote_id)
            if row is not None:
                return row
        return None

    def controls(self, owner):
        result = {}
        for _entry_id, identity, client in self._live():
            for pid, name in client.control_profiles.items():
                if self.owners.get((identity, pid)) == owner:
                    result[(identity, pid)] = name
        return result

    def control_source(self, server_id, profile_id):
        for _entry_id, _identity, client in self._live(server_id):
            if profile_id in client.control_profiles:
                return client
        return None

    def prepare_entity(self, owner, server_id, pid, domain, unique_id, legacy_ids):
        """Migrate known bridge-owned registry rows without renaming entity IDs."""
        registry = er.async_get(self.hass)
        device = self._device(owner, (server_id, pid))
        existing_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
        if existing_id:
            existing = registry.async_get(existing_id)
            if existing.config_entry_id != owner or existing.device_id != device.id:
                registry.async_update_entity(existing_id, config_entry_id=owner, device_id=device.id)
            return
        for legacy_id in legacy_ids:
            existing_id = registry.async_get_entity_id(domain, DOMAIN, legacy_id)
            if not existing_id:
                continue
            existing = registry.async_get(existing_id)
            if existing.config_entry_id != owner:
                continue
            registry.async_update_entity(existing_id, new_unique_id=unique_id, device_id=device.id)
            return


def publications(hass):
    key = DOMAIN + "_profile_publications"
    if key not in hass.data:
        hass.data[key] = ProfilePublications(hass)
    return hass.data[key]
