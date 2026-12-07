"""Profile-owned live workout buttons across independently authorized routes."""
from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .publication import publications, profile_device, control_identity

ACTIONS = {
    "start": "Start workout", "force_start": "Force start workout", "pause": "Pause workout",
    "resume": "Resume workout", "stop": "Finish and save workout", "discard": "Discard current workout",
}


async def async_setup_entry(hass, entry, async_add_entities):
    pool = publications(hass)
    known = {}

    @callback
    def refresh():
        profiles = pool.controls(entry.entry_id)
        wanted = {(server, pid, action) for server, pid in profiles for action in ACTIONS}
        new = []
        for server, pid, action in sorted(wanted - known.keys()):
            unique_id = control_identity(server, pid, action)
            pool.prepare_entity(entry.entry_id, server, pid, "button", unique_id,
                [f"{entry.entry_id}:{pid}:{action}"])
            entity = WorkoutButton(pool, server, pid, profiles[server, pid], action)
            known[server, pid, action] = entity
            new.append(entity)
        if new:
            async_add_entities(new)
        for entity in known.values():
            if getattr(entity, "hass", None):
                entity.async_write_ha_state()

    entry.async_on_unload(pool.listen(entry.entry_id, "button", refresh))
    pool.refresh()


class WorkoutButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, pool, server_id, profile, name, action):
        self.pool, self.server_id, self.profile, self.action = pool, server_id, profile, action
        self._attr_unique_id = control_identity(server_id, profile, action)
        self._attr_name = ACTIONS[action]
        self._attr_device_info = profile_device(server_id, profile, name)

    @property
    def available(self):
        return self.pool.control_source(self.server_id, self.profile) is not None

    async def async_press(self):
        client = self.pool.control_source(self.server_id, self.profile)
        if client is None:
            raise HomeAssistantError("Workout controls are no longer permitted or connected")
        try:
            await client._fitness_request("fitness/control", profile=self.profile, action=self.action)
        except (RuntimeError, TimeoutError) as error:
            raise HomeAssistantError(str(error)) from error
