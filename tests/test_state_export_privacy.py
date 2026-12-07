"""Generic state exports never re-export another Fitness connection's mirror."""
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant import config_entries
from homeassistant.helpers import entity_registry as er

from custom_components.fitness_bridge.client import FitnessBridgeClient
from core_helpers import create_hass, close_hass


def entry(hass, ident, domain):
    value = config_entries.ConfigEntry(
        domain=domain, title=ident, entry_id=ident, version=2, minor_version=1,
        source=config_entries.SOURCE_USER, unique_id=ident, data={}, options={},
        discovery_keys=MappingProxyType({}), subentries_data=[])
    hass.config_entries._entries[ident] = value
    return value


@pytest.mark.asyncio
async def test_renamed_fitness_metric_is_hidden_and_external_sensor_remains_eventful(tmp_path):
    hass = await create_hass(tmp_path)
    caller = FitnessBridgeClient(hass, url="ws://127.0.0.1/unused", token="fixture" * 8,
                                 server_id="server-a", connection_id="shared-a")
    caller._ws = SimpleNamespace(closed=False, send_json=AsyncMock())
    try:
        registry = er.async_get(hass)
        bridge_b = entry(hass, "server-b-route", "fitness_bridge")
        outside = entry(hass, "external-ha-sensors", "polar")
        protected = registry.async_get_or_create("sensor", "fitness_bridge", "server-b:private-pulse",
            config_entry=bridge_b, suggested_object_id="fitness_profile_heart_rate")
        protected = registry.async_update_entity(protected.entity_id, new_entity_id="sensor.renamed_private_pulse")
        # A Fitness-looking name does not make an external HA sensor private;
        # the policy is based on actual registry ownership, not a name prefix.
        public = registry.async_get_or_create("sensor", "polar", "external-steps",
            config_entry=outside, suggested_object_id="fitness_external_steps")
        hass.states.async_set(protected.entity_id, "91", {"private_measurement": "fixture health value"})
        hass.states.async_set(public.entity_id, "1200", {"unit_of_measurement": "steps"})
        await hass.async_block_till_done()

        async def request(operation, **fields):
            caller._ws.send_json.reset_mock()
            await caller._handle_request({"id": "fixture-request", "operation": operation, **fields}, ws=caller._ws)
            reply = caller._ws.send_json.call_args.args[0]
            assert reply["success"]
            return reply["result"]

        assert await request("state/get", entity_id=protected.entity_id) is None
        external = await request("state/get", entity_id=public.entity_id)
        assert external["state"] == "1200"
        listed = await request("state/list", domain="sensor")
        assert [row["entity_id"] for row in listed] == [public.entity_id]
        subscribed = await request("state/subscribe", entity_ids=[protected.entity_id, public.entity_id])
        assert subscribed == {"subscribed": [public.entity_id]}

        caller._ws.send_json.reset_mock()
        # An old subscription must also be checked at event time (for example,
        # a registry owner may change after the subscription was accepted).
        caller._subscriptions.add(protected.entity_id)
        hass.states.async_set(protected.entity_id, "99", {"private_measurement": "withdrawn value"})
        hass.states.async_set(public.entity_id, "1201", {"unit_of_measurement": "steps"})
        await hass.async_block_till_done()
        events = [call.args[0] for call in caller._ws.send_json.call_args_list]
        assert len(events) == 1
        assert events[0]["event"] == "state_changed"
        assert events[0]["state"]["entity_id"] == public.entity_id
        assert events[0]["state"]["state"] == "1201"
        # Filtering the export never mutates the user's HA state or registry.
        assert hass.states.get(protected.entity_id).state == "99"
        assert registry.async_get(protected.entity_id).config_entry_id == bridge_b.entry_id
    finally:
        caller._remove_state_listener()
        await close_hass(hass)
