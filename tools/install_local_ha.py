#!/usr/bin/env python3
"""Install one pinned HA component into an existing local Docker bind mount.

No compose up, HA upgrade, VPN change or remote daemon is supported. Requires
Python 3.10+, Linux renameat2, read/write access to the actual /config bind and
a private backup root outside that bind. Run as root when those paths require
it. --docker-sudo affects Docker calls only; it does not elevate file writes.
The caller supplies an unprefixed git archive plus independently pinned IDs.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import stat
import subprocess
import sys
import tarfile
import time
from urllib.parse import urlsplit
import uuid

COMPONENT = "custom_components/fitness_bridge"
MAX_BYTES = 128 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
LEGACY_STAGE = re.compile(r"\.fitness-bridge-stage-[0-9a-f]{32}")
OFFICIAL_IMAGES = {"ghcr.io/home-assistant/home-assistant", "homeassistant/home-assistant",
                   "docker.io/homeassistant/home-assistant"}


class DeployError(RuntimeError):
    pass


class Cancelled(BaseException):
    pass


def log(message):
    try:
        print("[HA component] " + message, flush=True)
    except OSError:
        # A closed terminal/log pipe must never interrupt rollback.
        pass


def no_symlinks(path, *, allow_missing=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise DeployError("An absolute path without '..' is required")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            if allow_missing:
                continue
            raise DeployError("Required path does not exist: " + str(current))
        if stat.S_ISLNK(mode):
            raise DeployError("Symlink path rejected: " + str(current))
    return path


def overlap(left, right):
    left, right = str(left).rstrip("/"), str(right).rstrip("/")
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).digest()


def tree_digest(node):
    entries = []
    for name, value in node.items():
        directory = isinstance(value, dict)
        mode, digest = ("40000", tree_digest(value)) if directory else value
        key = name.encode("utf-8")
        entries.append((key + (b"/" if directory else b""), mode.encode() + b" " + key + b"\0" + digest))
    raw = b"".join(value for _, value in sorted(entries))
    return hashlib.sha1(b"tree " + str(len(raw)).encode() + b"\0" + raw).digest()


def read_archive(path, revision, expected_tree, component_tree):
    no_symlinks(path)
    if not stat.S_ISREG(Path(path).stat().st_mode):
        raise DeployError("Archive must be a regular file")
    nodes, files, seen, size = {}, {}, set(), 0
    with tarfile.open(path, mode="r:") as archive:
        for count, item in enumerate(archive):
            if count >= 10000:
                raise DeployError("Archive contains too many entries")
            name = item.name.rstrip("/")
            parts = name.split("/")
            if (not name or len(name) > 4096 or name.startswith("/") or "\\" in name
                    or any(part in ("", ".", "..") for part in parts) or name in seen):
                raise DeployError("Unsafe or repeated archive path")
            seen.add(name)
            if item.mode & 0o7000 or not (item.isdir() or item.isreg() or item.issym()):
                raise DeployError("Unsupported archive entry: " + name)
            cursor = nodes
            for part in parts[:-1]:
                cursor = cursor.setdefault(part, {})
                if not isinstance(cursor, dict):
                    raise DeployError("Archive file/directory collision")
            if item.isdir():
                if not isinstance(cursor.setdefault(parts[-1], {}), dict):
                    raise DeployError("Archive file/directory collision")
                continue
            if parts[-1] in cursor:
                raise DeployError("Archive file/directory collision")
            is_component = name.startswith(COMPONENT + "/")
            if item.issym():
                if is_component:
                    raise DeployError("Component symlinks are not supported")
                data = item.linkname.encode("utf-8")
                mode = "120000"
            else:
                size += item.size
                if item.size < 0 or size > MAX_BYTES:
                    raise DeployError("Archive exceeds the unpacked size limit")
                stream = archive.extractfile(item)
                data = stream.read(item.size + 1)
                if len(data) != item.size:
                    raise DeployError("Truncated archive file")
                mode = "100755" if item.mode & 0o111 else "100644"
            cursor[parts[-1]] = (mode, blob(data))
            if item.isreg():
                files[name] = (data, 0o755 if mode == "100755" else 0o644)
        if archive.pax_headers.get("comment") != revision:
            raise DeployError("Git archive commit comment does not match the pinned revision")
    if tree_digest(nodes).hex() != expected_tree:
        raise DeployError("Full Git tree verification failed")
    try:
        component = nodes["custom_components"]["fitness_bridge"]
    except (KeyError, TypeError):
        raise DeployError("Pinned component is missing") from None
    if not isinstance(component, dict) or tree_digest(component).hex() != component_tree:
        raise DeployError("Component Git tree verification failed")
    try:
        manifest = json.loads(files[COMPONENT + "/manifest.json"][0])
        minimum = json.loads(files["hacs.json"][0])["homeassistant"]
        if manifest["domain"] != "fitness_bridge" or not isinstance(manifest["version"], str):
            raise ValueError()
        parse_version(minimum)
    except (KeyError, TypeError, ValueError):
        raise DeployError("Invalid manifest or HACS minimum version") from None
    component_files = {name[len(COMPONENT) + 1:]: value for name, value in files.items() if name.startswith(COMPONENT + "/")}
    if not component_files or "__init__.py" not in component_files:
        raise DeployError("Component has no entry point")
    return component_files, manifest, minimum


def parse_version(value):
    match = re.fullmatch(r"(\d{4})\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?", str(value))
    if not match:
        raise DeployError("Unrecognized Home Assistant Core version")
    major, minor, patch, prerelease, serial = match.groups()
    return int(major), int(minor), int(patch), {"a": 0, "b": 1, "rc": 2, None: 3}[prerelease], int(serial or 0)


class Docker:
    def __init__(self, endpoint, sudo=False):
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "unix" or parsed.netloc or parsed.query or parsed.fragment
                or not parsed.path.startswith("/") or ".." in Path(parsed.path).parts):
            raise DeployError("Only an explicit local unix:/// Docker socket is supported")
        if not stat.S_ISSOCK(os.stat(parsed.path).st_mode):
            raise DeployError("Docker endpoint is not a local Unix socket")
        self.prefix = (["sudo", "-n"] if sudo else []) + ["docker", "--host", endpoint]

    def run(self, args, *, data=None, timeout=30):
        try:
            environment = {key: value for key, value in os.environ.items()
                           if key not in {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_TLS"}}
            result = subprocess.run(self.prefix + list(args), input=data, capture_output=True,
                                    timeout=timeout, check=False, env=environment)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DeployError("Docker command failed or timed out: " + str(args[0])) from error
        if result.returncode:
            # Do not echo inspect/environment output or arbitrary daemon errors.
            raise DeployError("Docker command failed: " + str(args[0]))
        return result.stdout.decode("utf-8")


def compose_file(value, *, directory=None):
    """Resolve read-only Compose metadata, never a component write target."""
    path = Path(value)
    if not path.is_absolute():
        if directory is None or not Path(directory).is_absolute():
            raise DeployError("A relative Compose label needs an absolute project working directory")
        path = Path(directory) / path
    if not path.is_file() or "," in str(path):
        raise DeployError("Compose file must be a regular, unambiguous path")
    # Compose files can have legitimate symlink aliases. The actual /config
    # write path and component retain their separate no-symlink checks.
    return path


def compose_model(docker, arguments):
    model = json.loads(docker.run(["compose", *arguments, "config", "--format", "json"]))
    if not isinstance(model, dict) or not isinstance(model.get("services"), dict) or not model.get("name"):
        raise DeployError("Compose did not return a named project with services")
    return model


def association_issue(model, container, config_path):
    config = container["Config"]
    labels = config["Labels"]
    if model["name"] != labels["com.docker.compose.project"]:
        return "rendered project differs from the running container's project"
    service = model["services"].get(labels["com.docker.compose.service"])
    if not isinstance(service, dict):
        return "running HA service is absent from the rendered Compose project"
    if service.get("image") != config.get("Image"):
        return "rendered HA image differs from the running container's image reference"
    if service.get("container_name") and service["container_name"] != container.get("Name", "").lstrip("/"):
        return "rendered HA container name differs from the running container"
    mounts = [row for row in service.get("volumes", [])
              if isinstance(row, dict) and str(row.get("target", "")).rstrip("/") == "/config"]
    if len(mounts) != 1 or mounts[0].get("type") != "bind" or mounts[0].get("read_only") is True:
        return "rendered HA /config is not exactly one writable bind mount"
    source = mounts[0].get("source")
    if not isinstance(source, str) or not Path(source).is_absolute():
        return "rendered HA /config source is not an absolute local path"
    try:
        matches = Path(source).is_dir() and os.path.samefile(source, config_path)
    except OSError:
        matches = False
    if not matches:
        return "rendered HA /config source differs from the running container's bind"
    return None


def verify_compose_association(docker, compose, container, config_path):
    """Bind the requested model to the inspected service, not a legacy label string."""
    labels = container["Config"]["Labels"]
    model = compose_model(docker, ["-f", str(compose)])
    issue = association_issue(model, container, config_path)
    if issue is None:
        return
    # A config_files label is often a comma-separated base/override list, an old
    # filename, or a path alias. It is not authoritative. Only use its additional
    # read-only files when the supplied file belongs to that exact list and the
    # resolved base project already agrees with the inspected container.
    if model["name"] == labels["com.docker.compose.project"]:
        recorded = str(labels.get("com.docker.compose.project.config_files") or "")
        directory = labels.get("com.docker.compose.project.working_dir")
        try:
            files = [compose_file(value, directory=directory) for value in recorded.split(",") if value]
            if (files and any(os.path.samefile(path, compose) for path in files)
                    and not (len(files) == 1 and os.path.samefile(files[0], compose))):
                arguments = ["--project-name", labels["com.docker.compose.project"]]
                if directory:
                    working_dir = Path(directory)
                    if not working_dir.is_absolute() or not working_dir.is_dir():
                        raise DeployError("Recorded Compose project working directory is unavailable")
                    arguments += ["--project-directory", str(working_dir)]
                for path in files:
                    arguments += ["-f", str(path)]
                issue = association_issue(compose_model(docker, arguments), container, config_path)
                if issue is None:
                    log("Verified HA service and /config using its recorded Compose override files")
                    return
        except (DeployError, OSError, ValueError) as error:
            reason = str(error) if isinstance(error, DeployError) else type(error).__name__
            issue += "; recorded Compose files could not be resolved (" + reason + ")"
    # Include only selected path/ownership metadata, never compose output,
    # environment variables, configuration contents or Docker inspect dumps.
    details = {"supplied_file": str(compose),
               "recorded_files": str(labels.get("com.docker.compose.project.config_files") or "")[:1024],
               "project": str(labels.get("com.docker.compose.project") or "")[:128],
               "service": str(labels.get("com.docker.compose.service") or "")[:128]}
    raise DeployError("HA Compose association failed: " + issue + "; " + json.dumps(details))


def discover(docker, compose):
    compose = compose_file(compose)
    ids = docker.run(["compose", "-f", str(compose), "ps", "--status", "running", "-q"]).split()
    if not ids or any(not re.fullmatch(r"[a-f0-9]{12,64}", ident) for ident in ids):
        raise DeployError("Compose did not identify running containers")
    rows = json.loads(docker.run(["inspect", *dict.fromkeys(ids)]))
    candidates = []
    for row in rows:
        if not any(row.get("Id", "").startswith(ident) for ident in ids):
            raise DeployError("Unexpected Docker inspection identity")
        config, state = row.get("Config", {}), row.get("State", {})
        image = str(config.get("Image") or "")
        repository = image.split("@", 1)[0].split(":", 1)[0]
        if repository not in OFFICIAL_IMAGES or state.get("Running") is not True:
            continue
        labels = config.get("Labels") or {}
        if not labels.get("com.docker.compose.project") or not labels.get("com.docker.compose.service"):
            raise DeployError("HA container lacks Compose ownership labels")
        if str(labels.get("com.docker.compose.oneoff", "")).lower() == "true":
            raise DeployError("A one-off Compose container is not the HA service")
        candidates.append(row)
    if len(candidates) != 1:
        raise DeployError("Expected exactly one running official Home Assistant container")
    container = candidates[0]
    mounts = container.get("Mounts", [])
    configs = [mount for mount in mounts if mount.get("Destination", "").rstrip("/") == "/config"]
    if len(configs) != 1 or configs[0].get("Type") != "bind" or configs[0].get("RW") is not True:
        raise DeployError("HA /config must be exactly one writable bind mount; volumes are unsupported")
    for mount in mounts:
        destination = str(mount.get("Destination") or "")
        if mount is not configs[0] and overlap(destination, "/config/" + COMPONENT):
            raise DeployError("Another container mount overlaps the component")
    config_path = no_symlinks(configs[0].get("Source", ""))
    if not config_path.is_dir():
        raise DeployError("HA bind source is not an accessible local directory")
    verify_compose_association(docker, compose, container, config_path)
    return container, config_path


def reject_nested_mounts(config_path, target):
    # Docker's bind can carry host submounts that are absent from inspect.Mounts.
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            raw = line.split()[4]
            mount = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), raw)
            if mount != str(config_path) and mount.startswith(str(config_path).rstrip("/") + "/") and overlap(mount, target):
                raise DeployError("A host submount overlaps the component")


def inventory(directory):
    no_symlinks(directory)
    result = []
    for parent, directories, files in os.walk(directory, followlinks=False):
        for name in sorted(directories + files):
            path = Path(parent) / name
            mode = path.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise DeployError("Existing component has a link or special file: " + str(path))
            if stat.S_ISREG(mode):
                with path.open("rb") as stream:
                    while stream.read(1024 * 1024):
                        pass
            result.append(path)
    return result


def atomic_rename(source, target, *, exchange):
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "renameat2", None)
    if function is None:
        raise DeployError("Linux renameat2 is required for safe replacement")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(-100, os.fsencode(source), -100, os.fsencode(target), 2 if exchange else 1):
        number = ctypes.get_errno()
        raise DeployError("Atomic component rename failed: " + os.strerror(number))


def write_journal(directory, values):
    temporary = directory / "status.tmp"
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(values, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(directory / "status.json")


def best_effort_journal(directory, values):
    try:
        write_journal(directory, values)
    except OSError:
        log("Could not update the journal; continuing required rollback/restart")


def isolate_legacy_stages(config, parent, run):
    """Retain old installer staging trees outside HA's integration discovery.

    A dot prefix does not hide a directory from Core's custom-component loader.
    Only the old installer's exact generated name and manifest are eligible;
    unrelated duplicate integrations must be resolved explicitly.
    """
    candidates = []
    for path in parent.iterdir():
        if path.name == "fitness_bridge":
            continue
        manifest_path = path / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get("domain") != "fitness_bridge":
            continue
        if not LEGACY_STAGE.fullmatch(path.name):
            raise DeployError("Another directory declares fitness_bridge: " + path.name)
        no_symlinks(path)
        inventory(path)
        candidates.append(path)
    relocated = []
    for path in candidates:
        retained = config / (".fitness-bridge-retained-" + uuid.uuid4().hex)
        record = {"source": str(path), "retained": str(retained)}
        # Record the destination before moving, so interrupted repairs remain
        # recoverable. Both paths are on the verified configuration filesystem.
        relocated.append(record)
        write_journal(run, {"phase": "isolating_legacy_stages", "legacy_stages": relocated})
        atomic_rename(path, retained, exchange=False)
        log("Retained legacy staging tree outside integration discovery: " + str(retained))
    return relocated


COMPILE = """import base64,importlib.metadata,json,sys
rows=json.load(sys.stdin)
for name,data in rows.items(): compile(base64.b64decode(data),name,'exec')
print(json.dumps({'core':importlib.metadata.version('homeassistant'),'compiled':len(rows)}))
"""
CONFIG = """import hashlib,ipaddress,json,os,pathlib,socket,ssl,urllib.request,urllib.error
from homeassistant.config import load_yaml_config_file
from homeassistant.util.yaml import Secrets
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): return None
def check():
 path='/config/configuration.yaml'; config=load_yaml_config_file(path,Secrets(pathlib.Path('/config')))
 http=config.get('http',{}) or {}; packages=(config.get('homeassistant',{}) or {}).get('packages',{}) or {}
 if not isinstance(http,dict) or not isinstance(packages,dict): raise ValueError()
 if any(not isinstance(value,dict) or 'http' in value for value in packages.values()): raise ValueError()
 port=http.get('server_port',8123)
 if isinstance(port,bool) or not isinstance(port,int) or not 1<=port<=65535: raise ValueError()
 hosts=http.get('server_host',['0.0.0.0','::'])
 if isinstance(hosts,str): hosts=[hosts]
 if not isinstance(hosts,list) or not 1<=len(hosts)<=8: raise ValueError()
 secure=bool(http.get('ssl_certificate')); scheme='https' if secure else 'http'
 urls=[]
 for host in hosts:
  if not isinstance(host,str) or '%' in host: raise ValueError()
  address=ipaddress.ip_address(host)
  if address.is_unspecified: address=ipaddress.ip_address('127.0.0.1' if address.version==4 else '::1')
  try:
   with socket.socket(socket.AF_INET if address.version==4 else socket.AF_INET6) as test: test.bind((str(address),0))
  except OSError: continue
  urls.append(scheme+'://'+('['+str(address)+']' if address.version==6 else str(address))+':'+str(port)+'/api/')
 for url in urls:
  try:
   opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
   with opener.open(url,timeout=3) as response: status=response.status
  except urllib.error.HTTPError as error: status=error.code
  except (OSError,ValueError): continue
  if status in (200,401):
   root=os.stat('/config')
   return {'ready':True,'url':url,'config_device':root.st_dev,'config_inode':root.st_ino,
           'configuration_sha256':hashlib.sha256(open(path,'rb').read()).hexdigest()}
 return {'error':'HA API is not ready at its configured local HTTP/TLS endpoint'}
try: print(json.dumps(check()))
except Exception: print(json.dumps({'error':'HA HTTP configuration could not be resolved safely; package-based HTTP or nonliteral hosts are unsupported'}))
"""
VERIFY = """import hashlib,json,pathlib,stat,sys
root=pathlib.Path('/config/custom_components/fitness_bridge'); expected=json.load(sys.stdin)
ok=True
for name,value in expected.items():
 path=root/name
 for ancestor in [path,*path.parents]:
  if ancestor==root.parent: break
  if ancestor.is_symlink(): ok=False
 if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=value['sha256'] or stat.S_IMODE(path.stat().st_mode)!=value['mode']: ok=False
print(json.dumps({'verified':ok}))
"""
LOAD = """import asyncio,json,pathlib,sys
from homeassistant import loader
from homeassistant.core import HomeAssistant
async def check():
 hass=HomeAssistant('/config')
 loader.async_setup(hass)
 loader.async_mount_config_dir(hass)
 try:
  for path in pathlib.Path('/config/custom_components').glob('*/manifest.json'):
   if path.parent.name=='fitness_bridge': continue
   try: manifest=json.loads(path.read_text())
   except (OSError,ValueError): continue
   if isinstance(manifest,dict) and manifest.get('domain')=='fitness_bridge':
    return {'loaded':False,'error':'duplicate_component','package':path.parent.name}
  integration=await loader.async_get_integration(hass,'fitness_bridge')
  if integration.pkg_path!='custom_components.fitness_bridge':
   return {'loaded':False,'error':'unexpected_package','package':integration.pkg_path}
  if integration.file_path.resolve()!=pathlib.Path('/config/custom_components/fitness_bridge').resolve():
   return {'loaded':False,'error':'unexpected_component_path'}
  if integration.version!=sys.argv[1]:
   return {'loaded':False,'error':'unexpected_component_version'}
  component=await integration.async_get_component()
  if not callable(getattr(component,'async_setup_entry',None)):
   return {'loaded':False,'error':'missing_config_entry_setup'}
  for platform in ('config_flow','sensor','button'):
   await integration.async_get_platform(platform)
  return {'loaded':True,'package':integration.pkg_path,'version':integration.version,
          'platforms':['config_flow','sensor','button']}
 except Exception as error:
  return {'loaded':False,'error':type(error).__name__,
          'module':getattr(error,'name',None)}
 finally:
  await hass.async_stop(force=True)
print(json.dumps(asyncio.run(check())))
"""
PROBE = """import json,pathlib,ssl,sys,urllib.request,urllib.error
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): return None
expected=sys.argv[1]; path=pathlib.Path('/config/custom_components/fitness_bridge/manifest.json')
ok=True
if expected:
 row=json.loads(path.read_text()); ok=row.get('domain')=='fitness_bridge' and row.get('version')==expected
try:
 opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
 response=opener.open(sys.argv[2],timeout=2); status=response.status
except urllib.error.HTTPError as error: status=error.code
except (OSError,ValueError): status=0
print(json.dumps({'ready':ok and status in (200,401),'status':status}))
"""


def verify_component_load(docker, container_id, expected_version):
    result = json.loads(docker.run(
        ["exec", container_id, "python3", "-c", LOAD, expected_version], timeout=60))
    if (result.get("loaded") is not True or result.get("package") != "custom_components.fitness_bridge"
            or result.get("version") != expected_version
            or result.get("platforms") != ["config_flow", "sensor", "button"]):
        # Only class/module/package identifiers are reported. Do not print an
        # arbitrary exception message which could contain configuration secrets.
        identifiers = {key: value for key in ("error", "module", "package")
                       if isinstance(value := result.get(key), str)
                       and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", value)}
        raise DeployError("Home Assistant component loader/import failed: " + json.dumps(identifiers))
    return result


def ready(docker, container_id, expected_version, timeout, endpoint):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            row = json.loads(docker.run(["inspect", container_id], timeout=min(10, max(1, deadline-time.monotonic()))))[0]
            state = row.get("State", {})
            if (row.get("Id") == container_id and state.get("Running") is True
                    and not state.get("Restarting") and state.get("Health", {}).get("Status") != "unhealthy"):
                probe = json.loads(docker.run(["exec", container_id, "python3", "-c", PROBE, expected_version or "", endpoint], timeout=min(5, max(1, deadline-time.monotonic()))))
                if probe.get("ready") is True:
                    return True
        except (DeployError, ValueError, KeyError, IndexError):
            pass
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    return False


def deploy(options, docker=None):
    for value in (options.revision, options.tree, options.component_tree):
        if not SHA.fullmatch(value):
            raise DeployError("Pinned revision/tree IDs must be 40 lowercase hexadecimal characters")
    if not 1 <= options.ready_timeout <= 900:
        raise DeployError("Readiness timeout must be between 1 and 900 seconds")
    files, manifest, minimum = read_archive(options.archive, options.revision, options.tree, options.component_tree)
    docker = docker or Docker(options.docker_host, options.docker_sudo)
    container, config = discover(docker, options.compose)
    container_id, image = container["Id"], container["Config"]["Image"]
    target, parent = config / COMPONENT, config / "custom_components"
    no_symlinks(target, allow_missing=True)
    reject_nested_mounts(config, target)
    backup_root = no_symlinks(options.backup_root, allow_missing=True)
    if overlap(backup_root, config):
        raise DeployError("Backup root must be outside the HA configuration bind")
    backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backup_root.stat().st_mode & 0o077:
        raise DeployError("Backup root must be private (mode 0700)")
    if not os.access(parent if parent.exists() else config, os.W_OK | os.X_OK):
        raise DeployError("HA bind is not writable; rerun the wrapper with filesystem privileges")
    code = {name: base64.b64encode(data).decode() for name, (data, _) in files.items() if name.endswith(".py")}
    compiled = json.loads(docker.run(["exec", "-i", container_id, "python3", "-c", COMPILE], data=json.dumps(code).encode()))
    if parse_version(compiled.get("core")) < parse_version(minimum):
        raise DeployError("Installed Home Assistant is older than pinned component minimum " + minimum + "; no upgrade was attempted")
    if compiled.get("compiled") != len(code):
        raise DeployError("HA interpreter did not compile every component Python file")
    preflight = json.loads(docker.run(["exec", container_id, "python3", "-c", CONFIG], timeout=40))
    if preflight.get("ready") is not True:
        raise DeployError(preflight.get("error") or "HA HTTP readiness preflight failed")
    config_stat = config.stat()
    if ((preflight.get("config_device"), preflight.get("config_inode")) != (config_stat.st_dev, config_stat.st_ino)
            or preflight.get("configuration_sha256") != hashlib.sha256((config / "configuration.yaml").read_bytes()).hexdigest()):
        raise DeployError("The local bind path does not identify the same /config seen inside the container")
    endpoint = preflight["url"]
    parent.mkdir(mode=0o755, exist_ok=True)
    lock = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stage = None
    swapped = False
    existed = False
    run = None
    details = {}
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeployError("Another component deployment holds the directory lock") from None
        no_symlinks(target, allow_missing=True)
        existed = target.exists()
        if existed and not target.is_dir():
            raise DeployError("Existing component is not a directory")
        previous = ""
        original_identity = (target.stat().st_dev, target.stat().st_ino) if existed else None
        entries = inventory(target) if existed else []
        if existed:
            try:
                old_manifest = json.loads((target / "manifest.json").read_text())
                if old_manifest.get("domain") != "fitness_bridge":
                    raise ValueError()
                previous = str(old_manifest.get("version") or "")
            except (OSError, ValueError):
                raise DeployError("Existing target is not an identifiable fitness_bridge component") from None
        run = backup_root / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8])
        run.mkdir(mode=0o700)
        if existed:
            with tarfile.open(run / "previous-component.tar", "w", format=tarfile.PAX_FORMAT) as backup:
                for path in [target, *entries]:
                    backup.add(path, arcname="fitness_bridge" + ("/" + str(path.relative_to(target)) if path != target else ""), recursive=False)
        legacy_stages = isolate_legacy_stages(config, parent, run)
        # Core scans every directory directly under custom_components, including
        # hidden ones. Keep both the candidate and exchanged old tree outside it
        # throughout activation, restart, rollback and cross-filesystem retention.
        stage = config / (".fitness-bridge-stage-" + uuid.uuid4().hex)
        stage.mkdir(mode=0o700)
        if stage.stat().st_dev != parent.stat().st_dev:
            raise DeployError("Staging and live component must share the verified configuration filesystem")
        for name, (data, mode) in files.items():
            path = stage / name
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            path.chmod(mode)
        owner = (target if existed else parent).stat()
        for path in [stage, *inventory(stage)]:
            if os.geteuid() == 0:
                os.chown(path, owner.st_uid, owner.st_gid)
        stage.chmod(stat.S_IMODE(owner.st_mode) if existed else 0o755)
        details = {"phase": "prepared", "revision": options.revision, "tree": options.tree,
            "component_tree": options.component_tree, "container_id": container_id, "image": image,
            "config": str(config), "target": str(target), "stage": str(stage), "previous_version": previous,
            "new_version": manifest["version"], "had_previous_component": existed,
            "legacy_stages": legacy_stages}
        write_journal(run, details)
        # Refuse a changed daemon/container/mount association before touching the
        # live component. Signals are delayed only across the atomic swap/flag.
        current, current_config = discover(docker, options.compose)
        if current["Id"] != container_id or current_config != config or current["Mounts"] != container["Mounts"]:
            raise DeployError("Container or mount ownership changed during preparation")
        no_symlinks(target, allow_missing=True)
        if ((target.stat().st_dev, target.stat().st_ino) if target.exists() else None) != original_identity:
            raise DeployError("The target component changed during preparation")
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            atomic_rename(stage, target, exchange=existed)
            swapped = True
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        write_journal(run, {**details, "phase": "installed_waiting_for_ha"})
        expected = {name: {"sha256": hashlib.sha256(data).hexdigest(), "mode": mode} for name, (data, mode) in files.items()}
        verified = json.loads(docker.run(["exec", "-i", container_id, "python3", "-c", VERIFY], data=json.dumps(expected).encode()))
        if verified.get("verified") is not True:
            raise DeployError("Installed component files do not match inside the exact container")
        verify_component_load(docker, container_id, manifest["version"])
        log("Core discovered the canonical component and imported its config flow, sensors and controls")
        log("Installed pinned component " + manifest["version"] + "; restarting exact container " + container_id[:12])
        docker.run(["restart", "--time", "30", container_id], timeout=75)
        if not ready(docker, container_id, manifest["version"], options.ready_timeout, endpoint):
            raise DeployError("Home Assistant API readiness did not recover within the deadline")
        verified = json.loads(docker.run(["exec", "-i", container_id, "python3", "-c", VERIFY], data=json.dumps(expected).encode()))
        if verified.get("verified") is not True:
            raise DeployError("Installed component changed during Home Assistant startup")
        loaded = verify_component_load(docker, container_id, manifest["version"])
        write_journal(run, {**details, "phase": "succeeded", "component_import": loaded})
        log("HA API ready; canonical Core component/platform imports and installed bytes verified; live Fitness pairing/entities were not tested")
        log("Retained backup and journal: " + str(run))
        return run
    except BaseException as error:
        if swapped:
            # Ignore repeated interactive cancellation until the rollback is
            # finished. SIGKILL/power failure cannot be handled by any process.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            log("Install did not finish; restoring the previous component")
            try:
                no_symlinks(target)
                atomic_rename(stage, target, exchange=True) if existed else atomic_rename(target, stage, exchange=False)
                best_effort_journal(run, {**details, "phase": "restored_waiting_for_ha", "failure": type(error).__name__})
                docker.run(["restart", "--time", "30", container_id], timeout=75)
                recovered = ready(docker, container_id, previous, options.ready_timeout, endpoint)
                if recovered and previous:
                    try:
                        verify_component_load(docker, container_id, previous)
                    except (DeployError, ValueError):
                        recovered = False
                best_effort_journal(run, {**details, "phase": "rolled_back" if recovered else "rollback_not_ready"})
                log("Previous component restored; HA readiness/import " + ("verified" if recovered else "not verified; inspect the retained journal"))
            except BaseException as rollback_error:
                if run:
                    best_effort_journal(run, {**details, "phase": "rollback_failed", "failure": type(rollback_error).__name__})
                raise DeployError("Automatic rollback could not finish; retained backup: " + str(run)) from rollback_error
        raise
    finally:
        os.close(lock)
        # Retain exact old/failed trees, including modes/owners. Never broadly
        # delete an existing component. Across filesystems retain the hidden
        # staging path outside custom_components instead of copying/deleting it
        # implicitly. A retained tree must never become another HA integration.
        if stage is not None and stage.exists() and run is not None:
            retained = run / "retained-component"
            try:
                os.rename(stage, retained)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    log("Retained staging tree: " + str(stage))
                else:
                    log("Retained original/failed tree outside integration discovery: " + str(stage))
            else:
                log("Retained exact component tree: " + str(retained))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compose", "archive", "revision", "tree", "component-tree", "backup-root", "docker-host"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--docker-sudo", action="store_true")
    parser.add_argument("--ready-timeout", type=float, default=180)
    options = parser.parse_args(argv)
    def cancelled(signum, frame):
        raise Cancelled("Deployment interrupted")
    signal.signal(signal.SIGINT, cancelled)
    signal.signal(signal.SIGTERM, cancelled)
    try:
        deploy(options)
    except (DeployError, OSError, ValueError, tarfile.TarError, Cancelled, KeyboardInterrupt) as error:
        log("FAILED: " + str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
