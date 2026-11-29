# nitops trusted gateway contract (SLB → Higress)

Status: full mode promoted 2026-11-29. Live per-node, WSS, MCP/SSE, negative
header/source and HK certificate/delivery evidence is recorded in
`docs/engineering/inventory/2026-11-29-slb-higress-full-promotion.md`.
Residual items (nested legacy SAN coverage, Higress L4 exact-source policy, HK
failure-injection/renewal drills, #4588 retirement) are listed below. Parent:
BestNathan/nession#4719. Child: nitops#17.

This contract covers the nitops-owned private entrypoint only: LAN/VPN client ->
AdGuard -> SLB (TLS) -> Higress HTTP -> Service. The public path
(Cloudflare -> HK -> WireGuard/gost -> Higress HTTP) is nsible-owned; the legacy
router path (Cloudflare -> router -> SLB -> Higress TLS) remains load-bearing
until the parent cutover retires it (#4588).

## Source of truth

| Artifact | Purpose |
|---|---|
| `components/slb/nession-http/policy.json` | Reviewed interface fixture: exact private host set, canary alias, upstream, header/streaming/trust invariants, pinned Nession revision |
| `scripts/slb/gateway_contract.py` | Deterministic renderer/validator; `check` fails on ConfigMap drift and on unsafe mutations |
| `components/slb/nginx-proxy/configmap-nession-http.yaml` | Rendered ConfigMap (full mode); mounted through a projected `nginx-sites` volume |
| `scripts/slb/test_gateway_contract.py`, `tests/slb/test-nession-http-canary.sh` | Deterministic policy/render tests and real `nginx -t` |
| `docs/engineering/inventory/2026-11-28-higress-slb-baseline.md` | Sanitized live baseline with timestamps, commands and observed source model |
| `docs/engineering/inventory/2026-11-29-slb-higress-full-promotion.md` | Full-mode promotion readback: revisions, fingerprints, per-node probes, WSS/MCP/SSE, negatives, HK certificate/delivery and residual items |

The fixture pins `BestNathan/nession@378794ddf00f61b28563a9068f89ed69c5369fa6`
and the reviewed policy file hash. `gateway_contract.py verify-nession
--nession-dir <checkout>` re-derives the host set from the Nession policy and
fails on any drift.

## Invariants

1. **Exact hosts only.** The Nession block uses the 23 reviewed private FQDNs as
   `server_name` values. No wildcard authorizes a Nession host. The public MCP
   host (`staging-mcp-nession.bestnathan.top`) and the disabled production MCP
   host (`mcp-nession.bestnathan.top`) are rejected from the private block.
2. **SLB is the only private TLS terminator.** It uses the managed wildcard
   generation at `/etc/nginx/certs-active/current/`. No private key is copied
   out, and the HK certificate is never mounted by the SLB.
3. **Plaintext HTTP to Higress.** Migrated hosts use
   `http://higress-gateway.higress-system.svc.cluster.local:80`; `proxy_ssl_*`
   is forbidden for this block. The legacy `*.bestnathan.top` vhost keeps its
   TLS hop until the coordinated retirement.
4. **Header sanitization at the entrypoint.** The block overwrites `Host`,
   `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and
   `X-Forwarded-Port`, and clears `Forwarded`. `X-Forwarded-For` must be
   `$remote_addr`, never `$proxy_add_x_forwarded_for`; client-supplied
   forwarding headers therefore cannot enter Higress through the SLB.
5. **Host/SNI consistency for the reviewed private set.** Each exact-host TLS
   block rejects a request when `$ssl_server_name` does not equal `$host`
   (`return 444`). A request whose Host is one reviewed private host and whose
   SNI is a different reviewed private host is therefore rejected by the
   selected exact block. Nginx re-selects the virtual server from the Host
   header after TLS, so a mismatch whose Host is not in this set falls to the
   legacy wildcard block; that legacy path is unchanged and outside this
   private block. Clients that omit SNI are rejected for these exact hosts.
6. **Single edge redirect.** The `:80` block returns one `308` to `https` for
   the same exact host set. The HTTPS block proxies directly; no second redirect
   is generated at SLB.
7. **Higress does not trust forwarded scheme.** The observed HCM is
   `use_remote_address: true`, `xff_num_trusted_hops: 0`, no scheme override.
   Scheme is transport-derived. A migrated host must therefore be routable on
   the HTTP listener without an ingress TLS redirect. The MCP staging ingress is
   excluded until Nession/GitOps removes its TLS block / `ssl-redirect`
   annotation; that is the merge-order dependency that reverted nitops PR #15.
8. **Scoped, not global.** No global trusted-hop, XFF, HCM or redirect setting
   is changed. Unrelated tenants and `nhome.local` keep their existing
   semantics.
9. **No public NodePort.** The router forwards only 80/443; NodePorts 31693
   (HTTP) and 32077 (HTTPS) are not published. NodePort/public exposure of the
   Nession routes remains prohibited.

## Source model and enforcement matrix

Observed: SLB pods are `hostNetwork`; their ClusterIP connections reach Higress
with the originating node's overlay/SNAT identity (for example `10.0.2.180`),
not the LAN node address. NodePort clients are SNATed to the same node identity.
An IP allowlist at Higress therefore cannot tell the SLB apart from another
hostNetwork workload or a NodePort client. Do not add a global XFF/trusted-hop
setting to work around this.

| Layer | Control | Owner | State |
|---|---|---|---|
| L1 public | Router only 80/443; NodePorts not forwarded; Cloudflare reaches HK only | operator / nsible | observed; WAN firewall closure is an operational gate |
| L2 LAN/VPN | AdGuard answers -> SLB; private trust boundary is LAN/VPN | Nession / operator | observed |
| L3 SLB | Exact hosts, TLS termination, header sanitization, HTTP upstream | nitops | implemented in this repo |
| L4 Higress | Zero trusted hops; no XFP/XFF trust; per-host source policy | nitops / Nession GitOps | current HCM verified; scoped policy candidate **Pending** |
| L5 HK | Cloudflare source ACL, Host/SNI consistency, private upstream | nsible | nsible#1 **Pending** |

The scoped L4 candidate is a per-virtual-host RBAC `typed_per_filter_config`
(Envoy already loads `envoy.filters.http.rbac`) restricted to the reviewed
Nession virtual hosts, using `direct_remote_ip` (never XFF-derived `remote_ip`)
and the SLB node identity set. It is not wired into `components/higress` in this
change because a global NetworkPolicy/RBAC edit would affect unrelated tenants.
If the LAN/VPN boundary cannot be proven, require an authenticated-encryption
listener (mTLS or a per-entrypoint token) before enabling HTTP across the final
segment.

## Full private rollout and rollback

The checked-in ConfigMap is **full mode**: the 23 reviewed private FQDNs are
exact `server_name` values on both the `:80` redirect and the `:443` TLS block.
The SLB terminates TLS with the managed wildcard and proxies plaintext HTTP to
Higress. The public MCP staging host and the disabled production MCP host are
not in this block.

The inert canary alias `staging-canary-nession.bestnathan.top` remains available
as a rollback rendering. Render it explicitly with `--mode canary`; it rewrites
`Host` to `staging-nession.bestnathan.top` and proxies over HTTP. The alias is
not published in AdGuard, is not in the Nession registry, and the legacy router
returns `444` for it. It is a probe instrument, not a site.

Promotion and readback commands:

```sh
# 1. Review and edit mode in components/slb/nession-http/policy.json: "full"
python3 scripts/slb/gateway_contract.py render \
  > components/slb/nginx-proxy/configmap-nession-http.yaml
python3 scripts/slb/gateway_contract.py check \
  --nession-dir <reviewed-nession-checkout>
# 2. Open a PR, review the exact 23-host diff, merge under the approved rollout.
# 3. ArgoCD syncs components/slb; the config-reloader sidecar proves and reloads.
# 4. Repeat on every SLB node with ordinary trust (no -k):
curl --resolve staging-nession.bestnathan.top:443:<SLB_NODE_IP> \
  https://staging-nession.bestnathan.top/ -o /dev/null -w '%{http_code}\n'
```

Expected: `200` (or an application `401` for an authenticated route), no `308`
on the HTTPS request, and the Nession title/route rather than
`Welcome to Higress!`. Correlate the request in the Higress access log
(`authority=<host>`, route-specific `route_name`, `response_code`, `request_id`).

The 2026-11-29 readback recorded `200`/zero redirects for all 12 canonical
first-level hosts on all four nodes, WSS 101 plus authenticated frames, and the
MCP initialize/tools/SSE paths. The 11 nested legacy names route correctly but
are outside the current `*.bestnathan.top` SAN, so ordinary-trust clients fail
for those aliases; #4588 owns hostname retirement. See the promotion readback
for the exact serials, fingerprints and request IDs.

Rollback: set `mode` back to `canary` and re-render, or revert the ConfigMap
commit. The sidecar reloads the previous file; no certificate, DNS or legacy
router change is involved.

## Config reload and rollback

Mounted ConfigMap edits do not reload nginx by themselves. The `cert-reloader`
sidecar now computes a fingerprint of `nginx.conf` plus `conf.d/*.conf`, waits
for the mount to settle, runs `nginx -t`, reloads, and records the verified
fingerprint. A failed candidate is never reloaded: the last known-good workers
keep serving, and the loop retries with backoff. A certificate failure does not
block a valid config reload. The DaemonSet's `checksum/slb-reloader` annotation
still rolls pods when the script itself changes; policy changes do not require a
pod restart.

## Stable Higress upstream contract for HK / nsible

- **Protocol:** HTTP only, port 80, for migrated Nession routes. NodePort
  `31693`. NodePort `32077` (TLS) is not part of the migrated path; the legacy
  Higress TLS route is retired separately (#4588).
- **Endpoint pool:** do not pin a single node. Use all eligible node addresses
  (`31693`) or an equivalent private HA endpoint; select only Ready endpoints.
  The current gateway has two replicas, so one node failure leaves one endpoint.
- **Health check:** a TCP connect on `31693` is insufficient because routing is
  Host-based. Use a non-mutating Host-scoped probe (for example `GET /` with the
  target Nession Host) and require the route-specific status.
- **Retries:** never replay a non-idempotent MCP POST (`initialize`,
  `tools/call`). Note the observed route retry policy includes
  `retriable-status-codes` and `num_retries: 2`; scope or disable retries for
  `/mcp` before cutover. Retry only connection failures of idempotent requests.
- **Failure behavior:** a node failure or endpoint removal must produce a
  connect failure (fast fail) rather than a long hang; HK fails over to another
  pool member for idempotent probes only.
- **Source:** HK's VPN/gost exit identity is nsible-owned; add it to the scoped
  L4 policy only after the VPN boundary is proven.

## WebSocket / SSE alignment

| Parameter | SLB Nession block | Higress effective | Requirement |
|---|---|---|---|
| HTTP version | 1.1 | 1.1 | Upgrade-capable |
| Upgrade / Connection | `$http_upgrade` / map | allowed | WSS 101 must pass end-to-end |
| `proxy_read_timeout` | 3600s | `stream_idle_timeout` 180s | heartbeat < 180s; recommend 20s, hard max 150s |
| `proxy_send_timeout` | 3600s | — | large frames / slow clients |
| Buffering | off | route timeout 0 | no SSE buffering at SLB |
| Upstream idle | — | 10s pooled | long-lived streams must not rely on idle reuse |
| Cloudflare | — | — | nsible must determine idle/stream limits; do not promise indefinite streams |

The MCP route already sets `higress.io/upstream-read-timeout: "86400"`; the SLB
side matches with 3600s and buffering off. On 2026-11-29 WSS 101 plus
authenticated frames and an SSE stream held for 65s (`retry: 3000`, colon
heartbeats) were recorded through the private path in the promotion readback.

## Operational gates

Gates 1–5 have live readback where noted. HK failure injection, renewal and
rollback drills, and #4588 retirement remain owner-gated.

1. **Off-path canary on every SLB node:** completed before promotion on
   2026-11-29 (200 and the Nession title on all four nodes) and retained as the
   rollback rendering; the canary alias is still not published.
2. **MCP HTTP dependency (Nession/GitOps):** the live staging Ingress now sets
   `higress.io/ssl-redirect: "false"` and keeps the `tls` block/SealedSecret for
   #4588. Authenticated `initialize`/`tools/list` succeeded through Higress
   `:31693` on all four nodes and through the HK public path; the legacy Origin
   CA Secret remains load-bearing until the cross-repository receipt.
3. **Full private rollout:** completed for the 12 canonical first-level hosts on
   all four SLB nodes over ordinary trust (`200`, zero redirects, no loop);
   `nhome.local` and unrelated sites were unchanged. The 11 nested legacy
   aliases route but are outside the current `*.bestnathan.top` SAN; #4588 owns
   hostname retirement. Exact serials and request IDs are in the readback.
4. **Negative source/header probes:** forged XFP/XFF through the SLB are
   replaced/ignored; direct Higress `:31693` with a forged XFP does not redirect
   or bypass auth; public/disabled MCP hosts are excluded from the private block;
   HK returns `403` for non-Cloudflare sources and `444` for private hosts. The
   scoped Higress L4 exact-source policy remains unwired (NodePort/hostNetwork
   SNAT residual risk); the query-token observation belongs to Nession/MCP log
   policy.
5. **WSS/SSE:** WSS 101 plus frames on all four nodes; SSE held for 65s with the
   negotiated 3s retry and heartbeats. HK/Cloudflare stream limits remain
   nsible-owned.
6. **Legacy retirement:** only after the cross-repository receipt with
   `noRemainingConsumer: true`; #4588 owns the retirement. Keep the router
   `nession.conf` TLS path until then.
