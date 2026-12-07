"""Local installer failure tests; never contact a Docker daemon or HA host."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("ha_deploy", Path(__file__).resolve().parents[1] / "tools/install_local_ha.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class FakeDocker:
    def __init__(self, compose, config, *, fail_ready=False):
        self.config = config
        self.fail_ready = fail_ready
        self.restarts = []
        self.calls = []
        self.rows = [{"Id": "a" * 64, "Config": {"Image": "ghcr.io/home-assistant/home-assistant:stable",
            "Labels": {"com.docker.compose.project.config_files": str(compose),
                       "com.docker.compose.project": "homeassistant", "com.docker.compose.service": "homeassistant"}},
            "State": {"Running": True, "Restarting": False},
            "Mounts": [{"Source": str(config), "Destination": "/config", "Type": "bind", "RW": True}]}]
        self.model = {"name": "homeassistant", "services": {"homeassistant": {
            "image": "ghcr.io/home-assistant/home-assistant:stable",
            "volumes": [{"type": "bind", "source": str(config), "target": "/config"}]}}}
        self.override_model = None

    def run(self, args, *, data=None, timeout=30):
        self.calls.append(args)
        if args[0] == "compose":
            if "config" in args:
                assert args[-3:] == ["config", "--format", "json"]
                return json.dumps(self.override_model if args.count("-f") > 1 and self.override_model else self.model)
            return "\n".join(row["Id"] for row in self.rows)
        if args[0] == "inspect":
            return json.dumps([row for row in self.rows if row["Id"] in args[1:]])
        if args[0] == "restart":
            assert args == ["restart", "--time", "30", "a" * 64]
            self.restarts.append(args[-1])
            return "a" * 64
        assert args[0] == "exec" and "a" * 64 in args
        code = args[args.index("-c") + 1]
        if code == helper.COMPILE:
            import base64
            rows = json.loads(data)
            for name, encoded in rows.items():
                compile(base64.b64decode(encoded), name, "exec")
            return json.dumps({"core": "2026.12.0", "compiled": len(rows)})
        if code == helper.CONFIG:
            info = self.config.stat()
            return json.dumps({"ready": True, "url": "https://127.0.0.1:9443/api/",
                "config_device": info.st_dev, "config_inode": info.st_ino,
                "configuration_sha256": helper.hashlib.sha256((self.config / "configuration.yaml").read_bytes()).hexdigest()})
        if code == helper.VERIFY:
            for name, expected in json.loads(data).items():
                path = self.config / helper.COMPONENT / name
                assert helper.hashlib.sha256(path.read_bytes()).hexdigest() == expected["sha256"]
                assert path.stat().st_mode & 0o777 == expected["mode"]
            return json.dumps({"verified": True})
        assert code == helper.PROBE
        assert args[-1] == "https://127.0.0.1:9443/api/"
        version = json.loads((self.config / helper.COMPONENT / "manifest.json").read_text())["version"]
        assert args[-2] == version
        return json.dumps({"ready": not (self.fail_ready and version == "0.32.0a1"), "status": 401})


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        component = self.repo / helper.COMPONENT
        component.mkdir(parents=True)
        (component / "manifest.json").write_text(json.dumps({"domain": "fitness_bridge", "version": "0.32.0a1"}))
        (component / "__init__.py").write_text("VERSION = 'new'\n")
        (self.repo / "hacs.json").write_text(json.dumps({"homeassistant": "2026.8.0"}))
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "fixture")
        revision = self.git("rev-parse", "HEAD").strip()
        archive = self.root / "source.tar"
        with archive.open("wb") as stream:
            subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=self.repo, stdout=stream, check=True)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "configuration.yaml").write_text("http:\n  server_port: 9443\n")
        self.target = self.config / helper.COMPONENT
        self.target.mkdir(parents=True)
        (self.target / "manifest.json").write_text(json.dumps({"domain": "fitness_bridge", "version": "0.31.0a3"}))
        (self.target / "__init__.py").write_text("VERSION = 'old'\n")
        (self.target / "__init__.py").chmod(0o640)
        self.compose = self.root / "docker-compose.yml"
        self.compose.write_text("services: {}\n")
        self.options = SimpleNamespace(compose=str(self.compose), archive=str(archive), revision=revision,
            tree=self.git("rev-parse", "HEAD^{tree}").strip(),
            component_tree=self.git("rev-parse", "HEAD:" + helper.COMPONENT).strip(),
            backup_root=str(self.root / "backups"), docker_host="unix:///unused-test.sock", docker_sudo=False,
            ready_timeout=1)
        self.signals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def tearDown(self):
        for sig, previous in self.signals.items():
            signal.signal(sig, previous)
        self.temporary.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True, stderr=subprocess.DEVNULL)

    def test_success_only_replaces_component_and_retains_backup_modes(self):
        unrelated = self.config / "custom_components" / "other"
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("untouched")
        docker = FakeDocker(self.compose, self.config)
        run = helper.deploy(self.options, docker)
        self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'new'\n")
        self.assertEqual((run / "retained-component" / "__init__.py").stat().st_mode & 0o777, 0o640)
        self.assertEqual((unrelated / "keep.txt").read_text(), "untouched")
        self.assertEqual(json.loads((run / "status.json").read_text())["phase"], "succeeded")
        self.assertEqual(len(docker.restarts), 1)

    def test_ambiguous_containers_fail_before_mutation(self):
        docker = FakeDocker(self.compose, self.config)
        other = copy.deepcopy(docker.rows[0])
        other["Id"] = "b" * 64
        docker.rows.append(other)
        with self.assertRaisesRegex(helper.DeployError, "exactly one"):
            helper.deploy(self.options, docker)
        self.assertFalse(docker.restarts)
        self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'old'\n")

    def test_path_labels_are_metadata_and_exact_live_service_is_verified(self):
        alias = self.root / "compose-alias.yml"
        alias.symlink_to(self.compose)
        labels = [str(alias), "docker-compose.yml", str(self.compose) + ",compose.override.yml",
                  "/old/path/no-longer-present/docker-compose.yml", ""]
        for recorded in labels:
            with self.subTest(recorded=recorded):
                docker = FakeDocker(self.compose, self.config)
                docker.rows[0]["Config"]["Labels"]["com.docker.compose.project.config_files"] = recorded
                row, config = helper.discover(docker, alias)
                self.assertEqual(row["Id"], "a" * 64)
                self.assertEqual(config, self.config)
                self.assertTrue(any("config" in call for call in docker.calls))
                self.assertFalse(docker.restarts)

    def test_recorded_overrides_must_include_supplied_file_and_match_live_bind(self):
        override = self.root / "compose.override.yml"
        override.write_text("services: {}\n")
        alias = self.root / "compose-alias.yml"
        alias.symlink_to(self.compose)
        docker = FakeDocker(self.compose, self.config)
        docker.override_model = copy.deepcopy(docker.model)
        docker.model["services"]["homeassistant"]["volumes"][0]["source"] = str(self.root / "unused-base-bind")
        docker.rows[0]["Config"]["Labels"].update({
            "com.docker.compose.project.config_files": "./compose-alias.yml,./compose.override.yml",
            "com.docker.compose.project.working_dir": str(self.root)})
        run = helper.deploy(self.options, docker)
        self.assertEqual(json.loads((run / "status.json").read_text())["phase"], "succeeded")
        self.assertEqual(len(docker.restarts), 1)
        self.assertTrue(any(call.count("-f") == 2 and "config" in call for call in docker.calls))

    def test_unrelated_or_divergent_recorded_models_fail_before_mutation(self):
        unrelated = self.root / "unrelated.yml"
        unrelated.write_text("services: {}\n")
        override = self.root / "compose.override.yml"
        override.write_text("services: {}\n")
        for include_requested in (False, True):
            with self.subTest(include_requested=include_requested):
                docker = FakeDocker(self.compose, self.config)
                docker.model["services"]["homeassistant"]["volumes"][0]["source"] = str(self.root / "wrong-bind")
                docker.override_model = copy.deepcopy(docker.model)
                first = self.compose if include_requested else unrelated
                docker.rows[0]["Config"]["Labels"]["com.docker.compose.project.config_files"] = str(first) + "," + str(override)
                with self.assertRaisesRegex(helper.DeployError, "rendered HA /config source differs"):
                    helper.deploy(self.options, docker)
                self.assertEqual(any(call.count("-f") == 2 for call in docker.calls), include_requested)
                self.assertFalse(docker.restarts)
                self.assertFalse(Path(self.options.backup_root).exists())
                self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'old'\n")

    def test_wrong_project_service_or_image_fails_before_mutation(self):
        cases = [("project", "wrong-project", "rendered project differs"),
                 ("service", "other-service", "service is absent"),
                 ("image", "ghcr.io/home-assistant/home-assistant:old", "image differs")]
        for key, value, message in cases:
            with self.subTest(key=key):
                docker = FakeDocker(self.compose, self.config)
                if key == "image":
                    docker.rows[0]["Config"]["Image"] = value
                else:
                    docker.rows[0]["Config"]["Labels"]["com.docker.compose." + key] = value
                with self.assertRaisesRegex(helper.DeployError, message) as error:
                    helper.deploy(self.options, docker)
                self.assertIn("supplied_file", str(error.exception))
                self.assertIn("recorded_files", str(error.exception))
                self.assertFalse(docker.restarts)
                self.assertFalse(Path(self.options.backup_root).exists())
                self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'old'\n")

    def test_symlink_component_fails_before_mutation(self):
        original = self.target.with_name("existing")
        self.target.rename(original)
        self.target.symlink_to(original, target_is_directory=True)
        docker = FakeDocker(self.compose, self.config)
        with self.assertRaisesRegex(helper.DeployError, "Symlink"):
            helper.deploy(self.options, docker)
        self.assertFalse(docker.restarts)
        self.assertTrue(self.target.is_symlink())

    def test_failed_readiness_restores_old_tree_and_restarts_same_container(self):
        docker = FakeDocker(self.compose, self.config, fail_ready=True)
        with self.assertRaisesRegex(helper.DeployError, "readiness"):
            helper.deploy(self.options, docker)
        self.assertEqual(len(docker.restarts), 2)
        self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'old'\n")
        self.assertEqual((self.target / "__init__.py").stat().st_mode & 0o777, 0o640)
        journals = list(Path(self.options.backup_root).glob("*/status.json"))
        self.assertEqual(json.loads(journals[0].read_text())["phase"], "rolled_back")

    def test_journal_failure_cannot_prevent_rollback_restart(self):
        docker = FakeDocker(self.compose, self.config)
        original = helper.write_journal
        def journal(path, values):
            if values["phase"] in {"succeeded", "restored_waiting_for_ha", "rolled_back"}:
                raise OSError("fixture full disk")
            original(path, values)
        with patch.object(helper, "write_journal", journal), self.assertRaises(OSError):
            helper.deploy(self.options, docker)
        self.assertEqual(len(docker.restarts), 2)
        self.assertEqual((self.target / "__init__.py").read_text(), "VERSION = 'old'\n")

    def test_real_core_loader_resolves_secret_port_and_local_api_probe(self):
        core_python = os.environ.get("HA_CORE_PYTHON")
        if not core_python:
            if importlib.util.find_spec("homeassistant") is None:
                self.skipTest("Optional Core loader check needs Home Assistant or HA_CORE_PYTHON")
            core_python = sys.executable
        class Api(BaseHTTPRequestHandler):
            redirect = False
            def do_GET(self):
                self.send_response(302 if Api.redirect else 401)
                if Api.redirect:
                    self.send_header("Location", "http://127.0.0.1:1/not-ha")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Api)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            (self.config / "configuration.yaml").write_text("http:\n  server_port: !secret ha_port\n  server_host: 127.0.0.1\nother:\n  password: !secret unrelated_secret\n")
            (self.config / "secrets.yaml").write_text(f"ha_port: {server.server_port}\nunrelated_secret: must-not-be-printed\n")
            code = helper.CONFIG.replace("'/config/", "'" + str(self.config) + "/").replace("'/config'", repr(str(self.config)))
            environment = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}
            result = subprocess.run([str(core_python), "-c", code], capture_output=True, text=True, env=environment, timeout=15, check=True)
            row = json.loads(result.stdout)
            self.assertTrue(row.get("ready"), row)
            self.assertEqual(row["url"], f"http://127.0.0.1:{server.server_port}/api/")
            self.assertNotIn("must-not-be-printed", result.stdout + result.stderr)
            Api.redirect = True
            result = subprocess.run([str(core_python), "-c", code], capture_output=True, text=True, env=environment, timeout=15, check=True)
            self.assertNotIn("ready", json.loads(result.stdout))
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
