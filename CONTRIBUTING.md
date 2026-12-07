# Contributing to HA-Fitness Bridge

Thanks for helping improve the Home Assistant bridge for Fitness Server.

## Scope

This repository owns the **Home Assistant side** of the Fitness ↔ Home Assistant connection. Changes should preserve the separation between the two projects:

- do not import Fitness Server internals into the Home Assistant integration;
- do not move Fitness-owned state, accounts, workouts, device ingestion or business logic into Home Assistant;
- keep the bridge optional so Fitness continues to work without Home Assistant;
- keep Home Assistant service execution explicitly allow-listed and target-bounded;
- do not add storage of Home Assistant access tokens or user credentials to Fitness Server.

## Compatibility

The bridge protocol is the compatibility boundary. Additive changes should remain backward-compatible where practical. Breaking protocol changes must increment the protocol version and document minimum compatible releases on both sides.

Unsupported protocol combinations should fail closed rather than guessing behavior.

## Pull requests

GitHub Actions are manual-only. Pushes, pull requests, metadata changes and merges
must not start workflows. Dispatch a finished validation only when explicitly
requested; document the local and host checks actually completed.

Please keep pull requests focused. For behavioral changes, include or update validation coverage where possible and describe:

- the Home Assistant lifecycle affected;
- the protocol/capability affected;
- whether the change is backward-compatible;
- the security/permission boundary involved;
- how reconnect, reload and unload behavior was tested.

Never commit production credentials, bridge pairing secrets, Home Assistant tokens, private URLs containing secrets, or exported user data.

## Local checks

At minimum, verify Python syntax for the integration and build the deterministic package:

```bash
python -m compileall custom_components/fitness_bridge
python tools/build_ha_bridge.py --output /tmp/HA-Fitness-Bridge.zip
```

The focused registry, lifecycle and flow tests use real Home Assistant Core
`2026.12.0` with Python `3.14`. Install `pytest`, `pytest-asyncio`, Home Assistant,
`aiousbwatcher==1.1.2`, `serialx==1.15.1` and `aiohasupervisor==0.11.0`, then run
the files listed in the manual validation workflow. The tests do not start a
user's HA configuration or connect to physical devices.

`tests/test_fitness_wire.py` is an additional manual integration check against a
sibling Fitness source checkout. Its header records the exact invocation and
the dependency distinction between HA Core's environment and Fitness's pinned
server environment. It uses real HTTP/WebSocket messages and production clients
and handlers, with unrelated image generation and mDNS startup omitted.

Before a release, also test against a real Home Assistant installation and a compatible Fitness Server.

## Local component installation helper

`tools/install_local_ha.py --help` documents the separately pinned, local Docker
component installer. It accepts a full unprefixed Git archive and exact commit,
tree and component-tree IDs. It verifies the actual HA configuration bind,
retains the old component, performs an atomic replacement, restarts the identified
container and rolls back on failure. Its success covers installed source bytes,
HA API readiness and an isolated Core loader check inside the same container:
the canonical `custom_components.fitness_bridge` package, its config flow,
sensor platform and button platform must import successfully before and after
restart. This does not start a second HA server or connect the bridge to Fitness.
Live config-entry setup, pairing and authorized profile entities still require
acceptance in the user's configuration. Conservative unsupported mount/HTTP
configurations fail before component replacement.

Staging and exchanged rollback trees stay **outside `custom_components`** at
every point, including when the backup directory is on another filesystem.
Core scans hidden directories too: a staging manifest declaring the same domain
can replace the canonical loader entry and produce an import of
`custom_components..fitness-bridge-stage-…`. The installer retains legacy trees
with its exact generated name and a matching manifest outside discovery before
restarting. It preserves their files and modes and records their new paths in
the backup journal. An unrelated duplicate domain is rejected before activation;
the installer does not remove another integration or user-created backup.

Compose association is verified against the resolved project, service, image
reference and actual writable `/config` bind. Legacy `config_files` label text
does not have to equal the supplied filename: relative paths, symlink aliases,
override lists and stale file labels are not authoritative container identity.
If the base file alone does not describe the live bind, recorded overrides are
read only when their file list includes the supplied file; the resolved result
must still match the running service. Missing or divergent ownership fails with
selected path/project/service diagnostics before component mutation. The actual
configuration bind and component write paths still reject symlinks, and the
host/container inode and configuration hash must agree before installation.

Run `python -m unittest discover -s tests -p test_local_installer.py` for its
failure scenarios. The real Core YAML/HTTP-loader case uses the current Python
when Home Assistant is installed, or the interpreter named by `HA_CORE_PYTHON`.
It is skipped otherwise; the fake-Docker cases never contact a daemon. The real
Core cases also reproduce the hidden-directory collision in the affected scan
order and import the actual packaged component with the production gate. An
API-ready process with a failed component import must roll back, not report
successful integration setup.
