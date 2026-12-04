"""Profile-owned live workout buttons."""
from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from .sensor import profile_device

ACTIONS={"start":"Start workout","force_start":"Force start workout","pause":"Pause workout",
         "resume":"Resume workout","stop":"Finish and save workout","discard":"Discard current workout"}

async def async_setup_entry(hass,entry,async_add_entities):
    client=entry.runtime_data
    registry=er.async_get(hass)
    known={}
    @callback
    def refresh():
        wanted={(pid,action) for pid in client.control_profiles for action in ACTIONS}
        if client.profile_snapshot_received:
            valid={entry.entry_id+":"+pid+":"+action for pid,action in wanted}
            for entity in er.async_entries_for_config_entry(registry,entry.entry_id):
                if entity.domain=="button" and entity.unique_id.startswith(entry.entry_id+":") and entity.unique_id not in valid:
                    registry.async_remove(entity.entity_id)
            for key in known.keys()-wanted:
                del known[key]
        for entity in known.values():
            if getattr(entity,"hass",None):
                entity.async_write_ha_state()
        new=[]
        for pid,action in sorted(wanted-known.keys()):
            entity=WorkoutButton(client,entry.entry_id,pid,action)
            known[pid,action]=entity
            new.append(entity)
        if new:
            async_add_entities(new)
    entry.async_on_unload(client.add_mirror_listener(refresh))
    refresh()

class WorkoutButton(ButtonEntity):
    _attr_has_entity_name=True
    _attr_should_poll=False
    def __init__(self,client,entry_id,profile,action):
        self.client,self.profile,self.action=client,profile,action
        self._attr_unique_id=entry_id+":"+profile+":"+action
        self._attr_name=ACTIONS[action]
        self._attr_device_info=profile_device(entry_id,profile,client.control_profiles[profile])
    @property
    def available(self):
        return self.client.connected and self.profile in self.client.control_profiles
    async def async_press(self):
        try:
            await self.client._fitness_request("fitness/control",profile=self.profile,action=self.action)
        except (RuntimeError,TimeoutError) as error:
            raise HomeAssistantError(str(error)) from error
