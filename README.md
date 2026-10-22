# Caddy with DNS providers, rate limiting and CrowdSec

Image: `ghcr.io/besendorf/caddy-njalla-ratelimit:latest`.

Includes the Njalla and Regfish DNS providers, Caddy rate limiting, the native
PROXY-protocol listener and the CrowdSec HTTP bouncer. The bouncer requires a
CrowdSec Local API and its API key in the Caddy configuration.

## Automatic builds

GitHub Actions builds on pushes to `main`, manual dispatch and the existing daily
03:00 UTC schedule. It pulls current Caddy 2 builder/runtime images and rebuilds
without a cached compilation step, so current upstream module releases are picked
up even when the base image has not changed. The image is published only after
the updater rollback checks and required-module checks pass. Pull requests run
the checks without publishing. Published images carry source/revision labels
and are tagged `latest` and `sha-<commit>`.

## Automatic deployment

`deploy/update-caddy.py` is a Linux host updater using Python's standard library
and Docker Compose. Copy the script and adapt `deploy/update-caddy.example.json`
to the server. Caddy's Compose image must match the configured registry image.

Example hourly user crontab entry:

```cron
17 * * * * /usr/bin/python3 /home/user/edge-security/update-caddy.py --config /home/user/edge-security/update-caddy.json >/dev/null 2>&1
```

The updater:

- Leaves Caddy stopped when an administrator has stopped it.
- Pulls the registry image and skips deployment when the image is unchanged.
- Requires this repository's source label, a revision label and all required modules.
- Validates the real Caddy configuration in a temporary Compose container with
  the existing environment, managed secrets and mounts. `--no-deps` prevents
  application containers from being started, and no service ports are published.
- Recreates only Caddy, using `up -d --no-deps --pull never caddy`.
- Checks the CrowdSec API connection, HTTPS service responses and the unchanged
  identity/state/start time/restart policy of protected containers such as Nextcloud.
- Restores the previous image if deployment checks fail. A rejected image is
  quarantined until a different build appears or an administrator uses `--retry`.

Logs rotate under the configured `state_dir` (`update.log`, three backups).
`status.json` records the last deployment outcome. A file lock prevents overlapping
runs. Failed checks and rollbacks exit nonzero and are recorded in the log; no
external notification service is configured. The updater never prunes images or
volumes. The most recent previous image has the local tag
`caddy-auto-rollback:previous`.

Use `--check-only` to pull and validate without replacing Caddy. Remove an entry
from `expected_unavailable_hosts` once that service is restored; the example
allows Nextcloud's existing 502 while its container is deliberately stopped.
Protected containers may be deliberately started separately later: the updater
preserves their state as it finds it rather than stopping or starting them.

The cron job deploys checked container images; it does not automatically replace
the updater script or host configuration. Review and install script changes
separately. GitHub can delay scheduled runs or disable schedules in inactive public
repositories, so check workflow activity and the updater's log when auditing
update freshness.
