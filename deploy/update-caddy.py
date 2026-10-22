#!/usr/bin/env python3
"""Pull, validate and deploy only Caddy; restore the previous image on failure."""
import argparse
import http.client
import json
import logging
import logging.handlers
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time

MODULES = {
    "caddy.listeners.proxy_protocol", "dns.providers.njalla",
    "dns.providers.regfish", "http.handlers.rate_limit",
    "crowdsec", "http.handlers.crowdsec",
}


def run(args, timeout=180):
    result = subprocess.run(args, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Command failed ({args[0]} {args[1]}): {result.stdout[-1500:]}")
    return result.stdout


class LocalHTTPS(http.client.HTTPSConnection):
    """Reach local Caddy while retaining the service's TLS SNI and certificate check."""
    def connect(self):
        raw = socket.create_connection(("127.0.0.1", 443), timeout=self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def health(hosts):
    results = {}
    for host in hosts:
        connection = LocalHTTPS(host, timeout=8)
        try:
            connection.request("GET", "/", headers={"User-Agent": "caddy-auto-update-health", "Connection": "close"})
            results[host] = connection.getresponse().status
        finally:
            connection.close()
    return results


class Updater:
    def __init__(self, config, command=run, probe=health, pause=time.sleep):
        self.config, self.command, self.probe, self.pause = config, command, probe, pause
        self.state = Path(config["state_dir"])
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.status_file = self.state / "status.json"
        self.previous = json.loads(self.status_file.read_text()) if self.status_file.exists() else {}

    def inspect(self, name, image=False):
        return json.loads(self.command(["docker", "image" if image else "container", "inspect", name]))[0]

    def record(self, **fields):
        data = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **fields}
        temporary = self.status_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n")
        temporary.replace(self.status_file)

    def protected_state(self):
        result = {}
        for name in self.config.get("protected_containers", []):
            c = self.inspect(name)
            result[name] = (c["Id"], c["State"]["Status"], c["State"]["StartedAt"],
                            c["HostConfig"]["RestartPolicy"]["Name"])
        return result

    def update(self, check_only=False, retry=False):
        container = self.config.get("container", "caddy")
        current = self.inspect(container)
        if not current["State"]["Running"]:
            logging.info("Caddy is stopped; leaving it stopped")
            return "stopped"
        labels = current["Config"]["Labels"]
        if labels.get("com.docker.compose.service") != "caddy":
            raise RuntimeError("Container is not the caddy Compose service")
        directory = labels["com.docker.compose.project.working_dir"]
        compose = ["docker", "compose", "--project-directory", directory,
                   "-p", labels["com.docker.compose.project"]]
        for filename in labels["com.docker.compose.project.config_files"].split(","):
            if not Path(filename).is_file():
                raise RuntimeError(f"Compose file does not exist: {filename}")
            compose += ["-f", filename]
        image = self.config["image"]
        effective = json.loads(self.command(compose + ["config", "--format", "json"]))
        if effective["services"]["caddy"]["image"] != image:
            raise RuntimeError("Configured Caddy image differs from updater image")
        protected = self.protected_state()
        self.command(["docker", "pull", image], timeout=900)
        candidate = self.inspect(image, image=True)
        candidate_id = candidate["Id"]
        candidate_labels = candidate["Config"].get("Labels") or {}
        if candidate_labels.get("org.opencontainers.image.source") != self.config["source"]:
            raise RuntimeError("Candidate image has an unexpected source label")
        if not candidate_labels.get("org.opencontainers.image.revision"):
            raise RuntimeError("Candidate image has no source revision label")
        if candidate_id == current["Image"]:
            logging.info("Caddy image is current: %s", candidate_id)
            self.record(status="current", image=candidate_id,
                        rejected_image=self.previous.get("rejected_image"))
            return "current"
        if self.previous.get("rejected_image") == candidate_id and not retry:
            logging.warning("Skipping previously rejected image %s; use --retry after investigation", candidate_id)
            return "quarantined"
        installed = self.command(["docker", "run", "--rm", "--network", "none",
                                  "--entrypoint", "caddy", image, "list-modules"])
        missing = MODULES - set(installed.splitlines())
        if missing:
            raise RuntimeError(f"Candidate lacks required modules: {sorted(missing)}")
        # Compose supplies existing managed secrets, environment and mounts.
        # This one-off only validates Caddy and publishes no service ports.
        self.command(compose + ["run", "--rm", "--no-deps", "-T", "--pull", "never",
                                "caddy", "caddy", "validate", "--config",
                                "/etc/caddy/Caddyfile", "--adapter", "caddyfile"])
        if self.protected_state() != protected:
            raise RuntimeError("Protected container state changed during validation")
        if check_only:
            logging.info("Candidate %s passed validation; check-only requested", candidate_id)
            return "validated"
        baseline = self.probe(self.config["health_hosts"])
        if any(code >= 500 for host, code in baseline.items()
               if host not in self.config.get("expected_unavailable_hosts", [])):
            raise RuntimeError("A normally available service is unhealthy before updating")
        self.command(["docker", "tag", current["Image"], "caddy-auto-rollback:previous"])
        deploy = compose + ["up", "-d", "--no-deps", "--pull", "never", "caddy"]
        try:
            self.command(deploy)
            failures = []
            for attempt in range(6):
                try:
                    new = self.inspect(container)
                    if not new["State"]["Running"] or new["Image"] != candidate_id:
                        raise RuntimeError("Replacement is not running the checked image")
                    self.command(["docker", "exec", container, "caddy", "crowdsec", "ping"], timeout=15)
                    if self.probe(self.config["health_hosts"]) != baseline:
                        raise RuntimeError("Service responses changed after replacement")
                    if self.protected_state() != protected:
                        raise RuntimeError("Protected container state changed after replacement")
                    self.record(status="updated", image=candidate_id, previous_image=current["Image"],
                                revision=candidate_labels["org.opencontainers.image.revision"])
                    logging.info("Updated Caddy to %s; service and protected-container checks passed", candidate_id)
                    return "updated"
                except Exception as error:
                    failures.append(str(error))
                    if attempt != 5:
                        self.pause(5)
            raise RuntimeError(failures[-1])
        except Exception as error:
            logging.error("Deployment failed; restoring previous image: %s", error)
            self.command(["docker", "tag", current["Image"], image])
            try:
                self.command(deploy)
                self.pause(5)
                restored = self.inspect(container)
                if not restored["State"]["Running"] or restored["Image"] != current["Image"]:
                    raise RuntimeError("Previous image is not running after rollback")
                if self.probe(self.config["health_hosts"]) != baseline:
                    raise RuntimeError("Service responses did not recover after rollback")
                if self.protected_state() != protected:
                    raise RuntimeError("Protected container state changed")
            except Exception as rollback_error:
                self.record(status="rollback_failed", rejected_image=candidate_id, error=str(rollback_error))
                raise RuntimeError(f"Rollback needs attention: {rollback_error}") from error
            self.record(status="rolled_back", image=current["Image"], rejected_image=candidate_id, error=str(error))
            raise RuntimeError("Candidate rejected; previous image restored") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    state = Path(config["state_dir"])
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.handlers.RotatingFileHandler(state / "update.log", maxBytes=1048576, backupCount=3)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[handler, logging.StreamHandler()])
    import fcntl  # The deployed updater runs on Linux.
    with (state / "update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("Another update is already running")
            return 0
        try:
            Updater(config).update(args.check_only, args.retry)
            return 0
        except Exception:
            logging.exception("Caddy update failed")
            return 1


if __name__ == "__main__":
    sys.exit(main())
