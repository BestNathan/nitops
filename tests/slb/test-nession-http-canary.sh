#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
TMP=$(mktemp -d /tmp/nitops-nession-http.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/conf.d" "$TMP/conf.d-full" "$TMP/certs" "$TMP/certs-active/current"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=*.bestnathan.top' \
  -keyout "$TMP/certs-active/current/tls.key" \
  -out "$TMP/certs-active/current/tls.crt" >/dev/null 2>&1
for name in default nhome bestnathan; do
  cp "$TMP/certs-active/current/tls.crt" "$TMP/certs/$name.crt"
  cp "$TMP/certs-active/current/tls.key" "$TMP/certs/$name.key"
done
printf 'events {}\nhttp {\n  include /etc/nginx/conf.d/*.conf;\n}\n' > "$TMP/nginx.conf"

python3 -I - "$TMP" <<'PY'
import sys
from pathlib import Path
import yaml
tmp = Path(sys.argv[1])
legacy = yaml.safe_load(Path("components/slb/nginx-proxy/configmap-sites.yaml").read_text())
(tmp / "conf.d" / "00-catch-all.conf").write_text(legacy["data"]["00-catch-all.conf"])
canary = yaml.safe_load(Path("components/slb/nginx-proxy/configmap-nession-http.yaml").read_text())
(tmp / "conf.d" / "10-nession-http.conf").write_text(canary["data"]["10-nession-http.conf"])
PY
python3 scripts/slb/gateway_contract.py render --mode full > "$TMP/full-configmap.yaml"
python3 -I - "$TMP" <<'PY'
import sys
from pathlib import Path
import yaml
tmp = Path(sys.argv[1])
full = yaml.safe_load((tmp / "full-configmap.yaml").read_text())
(tmp / "conf.d-full" / "10-nession-http.conf").write_text(full["data"]["10-nession-http.conf"])
PY

IMAGE=docker.io/library/nginx@sha256:2f4e10193b0c4f61472245e9d26cea78e7df7af266c7e7cf5e67353ee2731b51
NGINX_ARGS=(
  --rm --entrypoint nginx
  --add-host higress-gateway.higress-system.svc.cluster.local:127.0.0.1
  -v "$TMP/nginx.conf:/etc/nginx/nginx.conf:ro"
  -v "$TMP/certs:/etc/nginx/certs:ro"
  -v "$TMP/certs-active:/etc/nginx/certs-active:ro"
)

docker run "${NGINX_ARGS[@]}" -v "$TMP/conf.d-full:/etc/nginx/conf.d:ro" "$IMAGE" -t >/dev/null 2>&1
printf 'PASS: full migrated-host config is valid nginx syntax\n'
docker run "${NGINX_ARGS[@]}" -v "$TMP/conf.d:/etc/nginx/conf.d:ro" "$IMAGE" -t >/dev/null 2>&1
printf 'PASS: canary config with the legacy wildcard config is valid nginx syntax\n'

CANARY="$TMP/conf.d/10-nession-http.conf"
grep -q 'server_name staging-canary-nession.bestnathan.top;' "$CANARY"
grep -q 'proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;' "$CANARY"
grep -q 'proxy_set_header Host staging-nession.bestnathan.top;' "$CANARY"
grep -q 'proxy_set_header X-Forwarded-For $remote_addr;' "$CANARY"
grep -q 'proxy_set_header X-Forwarded-Proto https;' "$CANARY"
grep -q 'proxy_set_header Forwarded "";' "$CANARY"
grep -q 'if ($ssl_server_name != $host) { return 444; }' "$CANARY"
grep -q 'proxy_read_timeout 3600s;' "$CANARY"
grep -q 'proxy_send_timeout 3600s;' "$CANARY"
grep -q 'proxy_buffering off;' "$CANARY"
grep -q 'return 308 https://$host$request_uri;' "$CANARY"
if grep -q 'proxy_ssl_' "$CANARY"; then
  echo 'canary must not carry proxy_ssl_* directives' >&2
  exit 1
fi
if grep -q '\*\.bestnathan\.top' "$CANARY"; then
  echo 'canary must use exact server_name values, not a wildcard' >&2
  exit 1
fi
printf 'PASS: canary sanitizes forwarding headers and uses plaintext HTTP upstream\n'

# The legacy wildcard path stays on the TLS hop until the approved retirement.
grep -q 'proxy_pass https://higress-gateway.higress-system.svc.cluster.local:443;' \
  "$TMP/conf.d/00-catch-all.conf"
printf 'PASS: legacy wildcard path is unchanged\n'

FULL="$TMP/conf.d-full/10-nession-http.conf"
if grep -q 'staging-mcp-nession.bestnathan.top' "$FULL"; then
  echo 'full private block must not serve the public MCP host' >&2
  exit 1
fi
if grep -q '\*\.bestnathan\.top' "$FULL"; then
  echo 'full private block must not authorize a wildcard' >&2
  exit 1
fi
[ "$(grep -cE '^[[:space:]]*server_name ' "$FULL")" -eq 2 ]
printf 'PASS: full private block is exact-host only and excludes public MCP\n'

# Deterministic validator rejects the two unsafe rendered mutations.
python3 - "$TMP" <<'PY'
import sys
from pathlib import Path
import yaml
tmp = Path(sys.argv[1])
text = Path("components/slb/nginx-proxy/configmap-nession-http.yaml").read_text()
document = yaml.safe_load(text)
conf = document["data"]["10-nession-http.conf"]
mutations = {
    "tls-upstream": conf.replace(
        "proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;",
        "proxy_pass https://higress-gateway.higress-system.svc.cluster.local:443;"),
    "xff-append": conf.replace(
        "proxy_set_header X-Forwarded-For $remote_addr;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;"),
}
for name, mutated in mutations.items():
    document["data"]["10-nession-http.conf"] = mutated
    (tmp / (name + ".yaml")).write_text(yaml.safe_dump(document, sort_keys=False))
PY
for mutation in tls-upstream xff-append; do
  if python3 scripts/slb/gateway_contract.py check --configmap "$TMP/$mutation.yaml" >/dev/null 2>&1; then
    echo "unsafe mutation $mutation was accepted" >&2
    exit 1
  fi
  printf 'PASS: validator rejects %s mutation\n' "$mutation"
done
