#!/bin/sh
set -eu
image="${1:?image required}"
modules="$(docker run --rm --network none --entrypoint caddy "$image" list-modules)"
for module in caddy.listeners.proxy_protocol dns.providers.njalla dns.providers.regfish http.handlers.rate_limit crowdsec http.handlers.crowdsec; do
    printf '%s\n' "$modules" | grep -Fx "$module" >/dev/null || {
        echo "Missing required module: $module" >&2
        exit 1
    }
done
docker run --rm --network none --entrypoint caddy "$image" version
echo 'All required Caddy modules are present.'
