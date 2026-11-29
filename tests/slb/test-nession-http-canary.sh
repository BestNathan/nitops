#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
TMP=$(mktemp -d /tmp/nitops-nession-http.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/conf.d" "$TMP/conf.d-canary" "$TMP/certs" "$TMP/certs-active/current"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=*.bestnathan.top' \
  -keyout "$TMP/certs-active/current/tls.key" \
  -out "$TMP/certs-active/current/tls.crt" >/dev/null 2>&1
for name in default nhome bestnathan; do
  cp "$TMP/certs-active/current/tls.crt" "$TMP/certs/$name.crt"
  cp "$TMP/certs-active/current/tls.key" "$TMP/certs/$name.key"
done
printf 'events {}\nhttp {\n  include /etc/nginx/conf.d/*.conf;\n}\n' > "$TMP/nginx.conf"

# The checked-in ConfigMap is the promoted full-mode private entrypoint.
python3 -I - "$TMP" <<'PY'
import sys
from pathlib import Path
import yaml
tmp = Path(sys.argv[1])
legacy = yaml.safe_load(Path("components/slb/nginx-proxy/configmap-sites.yaml").read_text())
(tmp / "conf.d" / "00-catch-all.conf").write_text(legacy["data"]["00-catch-all.conf"])
full = yaml.safe_load(Path("components/slb/nginx-proxy/configmap-nession-http.yaml").read_text())
(tmp / "conf.d" / "10-nession-http.conf").write_text(full["data"]["10-nession-http.conf"])
PY
# Canary mode remains the documented rollback rendering.
python3 scripts/slb/gateway_contract.py render --mode canary > "$TMP/canary-configmap.yaml"
python3 -I - "$TMP" <<'PY'
import sys
from pathlib import Path
import yaml
tmp = Path(sys.argv[1])
legacy = yaml.safe_load(Path("components/slb/nginx-proxy/configmap-sites.yaml").read_text())
(tmp / "conf.d-canary" / "00-catch-all.conf").write_text(legacy["data"]["00-catch-all.conf"])
canary = yaml.safe_load((tmp / "canary-configmap.yaml").read_text())
(tmp / "conf.d-canary" / "10-nession-http.conf").write_text(canary["data"]["10-nession-http.conf"])
PY

IMAGE=docker.io/library/nginx@sha256:2f4e10193b0c4f61472245e9d26cea78e7df7af266c7e7cf5e67353ee2731b51
NGINX_ARGS=(
  --rm --entrypoint nginx
  --add-host higress-gateway.higress-system.svc.cluster.local:127.0.0.1
  -v "$TMP/nginx.conf:/etc/nginx/nginx.conf:ro"
  -v "$TMP/certs:/etc/nginx/certs:ro"
  -v "$TMP/certs-active:/etc/nginx/certs-active:ro"
)

docker run "${NGINX_ARGS[@]}" -v "$TMP/conf.d:/etc/nginx/conf.d:ro" "$IMAGE" -t >/dev/null 2>&1
printf 'PASS: promoted full migrated-host config is valid nginx syntax\n'
docker run "${NGINX_ARGS[@]}" -v "$TMP/conf.d-canary:/etc/nginx/conf.d:ro" "$IMAGE" -t >/dev/null 2>&1
printf 'PASS: canary rollback config with the legacy wildcard config is valid nginx syntax\n'

FULL="$TMP/conf.d/10-nession-http.conf"
CANARY="$TMP/conf.d-canary/10-nession-http.conf"

grep -Fq 'Nession private entrypoint (full mode)' "$FULL"
grep -Fq 'proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;' "$FULL"
grep -Fq 'proxy_set_header Host $host;' "$FULL"
grep -Fq 'proxy_set_header X-Forwarded-Host $host;' "$FULL"
grep -Fq 'proxy_set_header X-Forwarded-For $remote_addr;' "$FULL"
grep -Fq 'proxy_set_header X-Forwarded-Proto https;' "$FULL"
grep -Fq 'proxy_set_header Forwarded "";' "$FULL"
grep -Fq 'if ($ssl_server_name != $host) { return 444; }' "$FULL"
grep -Fq 'proxy_read_timeout 3600s;' "$FULL"
grep -Fq 'proxy_send_timeout 3600s;' "$FULL"
grep -Fq 'proxy_buffering off;' "$FULL"
grep -Fq 'return 308 https://$host$request_uri;' "$FULL"
if grep -q 'proxy_ssl_' "$FULL"; then
  echo 'promoted private block must not carry proxy_ssl_* directives' >&2
  exit 1
fi
if grep -q '\*\.bestnathan\.top' "$FULL"; then
  echo 'promoted private block must use exact server_name values, not a wildcard' >&2
  exit 1
fi
if grep -Fq 'staging-mcp-nession.bestnathan.top' "$FULL" || \
   grep -Fq 'mcp-nession.bestnathan.top' "$FULL"; then
  echo 'promoted private block must not serve the public MCP hosts' >&2
  exit 1
fi
[ "$(grep -cE '^[[:space:]]*server_name ' "$FULL")" -eq 2 ]
python3 - "$FULL" <<'PY'
import json
import sys
from pathlib import Path

policy = json.loads(
    Path("components/slb/nession-http/policy.json").read_text(encoding="utf-8"))
conf = Path(sys.argv[1]).read_text(encoding="utf-8")
names = set()
for line in conf.splitlines():
    line = line.strip()
    if line.startswith("server_name ") and line.endswith(";"):
        names.update(line[len("server_name "):-1].split())
assert names == set(policy["privateHosts"]), (
    len(names), len(policy["privateHosts"]), sorted(names ^ set(policy["privateHosts"])))
print("PASS: full private block serves exactly the %d reviewed hosts" % len(names))
PY
printf 'PASS: promoted block sanitizes forwarding headers and uses plaintext HTTP upstream\n'

grep -Fq 'Nession private entrypoint (canary mode)' "$CANARY"
grep -Fq 'server_name staging-canary-nession.bestnathan.top;' "$CANARY"
grep -Fq 'proxy_set_header Host staging-nession.bestnathan.top;' "$CANARY"
grep -Fq 'proxy_set_header X-Forwarded-For $remote_addr;' "$CANARY"
grep -Fq 'proxy_set_header X-Forwarded-Proto https;' "$CANARY"
grep -Fq 'proxy_set_header Forwarded "";' "$CANARY"
grep -Fq 'if ($ssl_server_name != $host) { return 444; }' "$CANARY"
if grep -q 'proxy_ssl_' "$CANARY"; then
  echo 'canary rollback must not carry proxy_ssl_* directives' >&2
  exit 1
fi
printf 'PASS: canary rollback remains exact-host and plaintext upstream\n'

# The legacy wildcard path stays on the TLS hop until the approved retirement.
grep -Fq 'proxy_pass https://higress-gateway.higress-system.svc.cluster.local:443;' \
  "$TMP/conf.d/00-catch-all.conf"
printf 'PASS: legacy wildcard path is unchanged\n'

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
