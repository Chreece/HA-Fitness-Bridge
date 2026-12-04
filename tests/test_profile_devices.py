"""HA registry identifiers and scoped button calls using the contract suite's entity doubles."""
import ast
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace


def test_sensors_and_controls_share_profile_device_and_preserve_entity_id():
    root=Path(__file__).parents[1]/"custom_components"/"fitness_bridge"
    env={"DeviceInfo":dict,"DOMAIN":"fitness_bridge","ButtonEntity":object,"SensorEntity":object,
         "callback":lambda f:f,"HomeAssistantError":RuntimeError}
    for path in (root/"sensor.py",root/"button.py"):
        module=ast.parse(path.read_text())
        module.body=[ast.ImportFrom(module="__future__",names=[ast.alias(name="annotations")],level=0)]+[
            n for n in module.body if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef,ast.Assign))]
        exec(compile(ast.fix_missing_locations(module),str(path),"exec"),env)
    pid="a"*32
    eid="sensor.fitness_"+pid+"_heart_rate"
    client=SimpleNamespace(control_profiles={pid:"Runner"},connected=True,_fitness_request=AsyncMock(),
                           mirror_entities=lambda:{eid:{"profile_id":pid,"attributes":{"fitness_profile_name":"Runner"}}})
    sensor=env["FitnessMirrorSensor"](client,eid,"entry")
    button=env["WorkoutButton"](client,"entry",pid,"discard")
    assert button._attr_device_info==sensor._attr_device_info=={
        "identifiers":{("fitness_bridge","entry:"+pid)},"manufacturer":"Fitness",
        "name":"Runner","via_device":("fitness_bridge","entry")}
    assert sensor.entity_id==eid
    assert env["profile_device"]("entry","b"*32,"Runner")["identifiers"]!=sensor._attr_device_info["identifiers"]
    assert env["profile_device"]("personal",pid,"Runner")["identifiers"]!=sensor._attr_device_info["identifiers"]
    asyncio.run(button.async_press())
    client._fitness_request.assert_awaited_once_with("fitness/control",profile=pid,action="discard")
    client.control_profiles={}
    assert not button.available
