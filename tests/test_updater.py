import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("updater", Path(__file__).parents[1] / "deploy/update-caddy.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.compose = Path(self.temp.name) / "compose.yml"
        self.compose.write_text("services: {}\n")
        self.image = "ghcr.io/example/caddy:latest"
        self.config = dict(image=self.image, source="https://github.com/example/caddy",
                           state_dir=self.temp.name, protected_containers=["nextcloud"],
                           health_hosts=["service.example"])
        self.current = "old"
        self.tag = "new"
        self.commands = []
        self.fail_health = False
        self.missing_module = False
        self.running = True

    def command(self, args, timeout=180):
        self.commands.append(args)
        if args[:3] == ["docker", "container", "inspect"]:
            if args[3] == "nextcloud":
                return json.dumps([dict(Id="protected", State=dict(Status="created", StartedAt="zero"),
                                        HostConfig=dict(RestartPolicy=dict(Name="no")))])
            labels = {"com.docker.compose.service": "caddy",
                      "com.docker.compose.project.working_dir": self.temp.name,
                      "com.docker.compose.project": "example",
                      "com.docker.compose.project.config_files": str(self.compose)}
            return json.dumps([dict(Image=self.current, State=dict(Running=self.running),
                                    Config=dict(Labels=labels))])
        if args[:3] == ["docker", "image", "inspect"]:
            return json.dumps([dict(Id=self.tag, Config=dict(Labels={
                "org.opencontainers.image.source": self.config["source"],
                "org.opencontainers.image.revision": "revision"}))])
        if args[:2] == ["docker", "run"]:
            modules = module.MODULES - ({"http.handlers.crowdsec"} if self.missing_module else set())
            return "\n".join(modules)
        if args[:2] == ["docker", "tag"]:
            if args[3] == self.image:
                self.tag = args[2]
            return ""
        if args[:2] == ["docker", "compose"]:
            if "config" in args:
                return json.dumps(dict(services=dict(caddy=dict(image=self.image))))
            if "up" in args:
                self.assertIn("--no-deps", args)
                self.assertEqual(args[-1], "caddy")
                self.current = self.tag
            return ""
        return ""

    def probe(self, hosts):
        return {hosts[0]: 503 if self.fail_health and self.current == "new" else 200}

    def updater(self):
        return module.Updater(self.config, self.command, self.probe, lambda _: None)

    def deployments(self):
        return [c for c in self.commands if c[:2] == ["docker", "compose"] and "up" in c]

    def test_missing_bouncer_prevents_deployment(self):
        self.missing_module = True
        with self.assertRaisesRegex(RuntimeError, "lacks required modules"):
            self.updater().update()
        self.assertEqual(self.deployments(), [])
        self.assertEqual(self.current, "old")

    def test_failed_health_restores_old_image_and_quarantines_candidate(self):
        self.fail_health = True
        with self.assertRaisesRegex(RuntimeError, "previous image restored"):
            self.updater().update()
        self.assertEqual(self.current, "old")
        self.assertEqual(len(self.deployments()), 2)
        state = json.loads((Path(self.temp.name) / "status.json").read_text())
        self.assertEqual(state["rejected_image"], "new")
        self.tag = "new"  # Next registry pull resolves to the same rejected build.
        self.assertEqual(self.updater().update(), "quarantined")
        self.assertEqual(len(self.deployments()), 2)

    def test_success_replaces_only_caddy(self):
        self.assertEqual(self.updater().update(), "updated")
        self.assertEqual(self.current, "new")
        self.assertEqual(len(self.deployments()), 1)
        validate = next(c for c in self.commands if "validate" in c)
        self.assertIn("--no-deps", validate)
        self.assertIn("--rm", validate)

    def test_stopped_caddy_is_not_started(self):
        self.running = False
        self.assertEqual(self.updater().update(), "stopped")
        self.assertEqual(self.deployments(), [])

    def test_check_only_never_replaces_container(self):
        self.assertEqual(self.updater().update(check_only=True), "validated")
        self.assertEqual(self.current, "old")
        self.assertEqual(self.deployments(), [])


if __name__ == "__main__":
    unittest.main()
