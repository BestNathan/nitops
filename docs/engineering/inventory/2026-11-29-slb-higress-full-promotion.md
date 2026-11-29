# SLB → Higress full-mode promotion readback — 2026-11-29

Read-only live verification for nitops#17 / BestNathan/nession#4719 after the
23-host private entrypoint was promoted from the inert canary to full mode.
No certificate issuance, DNS change, router change, unrelated workload restart
or HK configuration mutation was performed by this readback. Secret values,
bearer tokens and private keys are intentionally absent.

## Revisions and artifacts

| Item | Value |
|---|---|
| nitops promotion merge (PR #20) | `bbd4c028f78398c3e6aae03f7423a5da5210d381` |
| nitops reloader fix merge (PR #21) | `f71c4e24e935294baf69328048000600a75e3f10` |
| ArgoCD `slb` sync | Synced @ `f71c4e24e935294baf69328048000600a75e3f10`, Healthy, operation Succeeded |
| Reviewed Nession revision | `378794ddf00f61b28563a9068f89ed69c5369fa6` |
| Nession gateway policy sha256 | `6bd5834915dba08f409272643a14e00659106416a334e960d586ae2aee3825b3` |
| nitops policy mode | `full`; 23 private hosts, 1 public MCP host, 1 disabled public MCP host |
| Rendered Nession ConfigMap sha256 | `6c0df958c6a0e57c493dca3c64d5ce206f68a345ba83bc8b60aea0fa51e417f7` |
| Live `10-nession-http.conf` sha256 (all four pods) | `6c0df958c6a0e57c493dca3c64d5ce206f68a345ba83bc8b60aea0fa51e417f7` |
| Reloader aggregate fingerprint (`nginx.conf` + `00-catch-all.conf` + `10-nession-http.conf`) | `0f63849faedc0ec312e80676d34b662f7e4671ff0a18def16e3b98c746fbf5e5` |
| Reloader script sha256 / `checksum/slb-reloader` | `8730d84a9b4126e0106b2231d7d5f3904058e6c81964adcc4e2676a9b0a471c0` |
| Live ConfigMap `nginx-sites-nession` | resourceVersion `80088110`, uid `50d846d6-5f86-499b-8d69-0c608b522cec` |
| SLB image | `docker.io/library/nginx@sha256:2f4e10193b0c4f61472245e9d26cea78e7df7af266c7e7cf5e67353ee2731b51` |
| SLB DaemonSet | 4/4 ready, `hostNetwork: true`, ports 80/443 |

Aggregate fingerprint reproduced locally from the checked-in ConfigMaps:
`0f63849f…` equals the value the running sidecar recorded
(`reloaded site config fingerprint=0f63849f…`).

## Reloader defect found and fixed before the readback

The first sync of `bbd4c02` updated the ConfigMap, but every running worker
stayed on the canary configuration: the canary alias still returned the Nession
app, while `ui-nession.bestnathan.top` and `nession.bestnathan.top` still fell
through to the Higress console.

Root cause: projected ConfigMap volumes expose each key as a symlink into
`..data/`, and `config_fingerprint` collected files with `find -type f`. That
returned no `*.conf` entries, so the site-config branch returned early and never
reloaded. The initial canary deploy had masked this because the first config was
present when the pods started.

PR #21 accepts `-type f` and `-type l`, follows the symlink in `cat`, adds a
projected-volume regression test, and bumps the DaemonSet checksum. After the
rollout, all four pods report the full-mode file hash, the reloader logged
`reloaded site config fingerprint=0f63849f…`, and the live `config_fingerprint`
recomputed from `/etc/nginx/conf.d` matches the repository render.

## Private host routing

`<SLB_NODE_IP>` is one of `192.168.2.162`, `192.168.2.86`, `192.168.2.232`,
`192.168.2.224`. All probes used ordinary TLS trust (no `-k`) and the managed
wildcard serial `069F7B1E8B50D8D2B055F9DF6BABD3B06321` on every node.

| Host class | Count | Result on each of the four nodes |
|---|---|---|
| Canonical first-level hosts | 12 | `200` with `num_redirects=0`; Nession title `Nession - Distributed tmux Agent` |
| Nested legacy hosts | 11 | Routing returns `200` with `-k`; ordinary trust fails with curl 60 because the wildcard SAN is only `*.bestnathan.top` |

The 12 first-level hosts are the canonical LAN set: `agent-nession`,
`nession`, `preprod-agent-nession`, `preprod-nession`, `preprod-ui-nession`,
`staging-01-agent-nession`, `staging-01-nession`, `staging-01-ui-nession`,
`staging-agent-nession`, `staging-nession`, `staging-ui-nession`,
`ui-nession`. The 11 nested names (`agent.nession`, `staging.nession`,
`staging.ui.nession`, etc.) are legacy aliases: the routing block serves them,
but the existing `*.bestnathan.top` certificate cannot cover a second label.
This is a pre-existing certificate-scope limitation, not a regression from the
full-mode change; #4588 owns hostname retirement. If the nested names must
remain ordinary-trust consumers, a separately scoped nested SAN certificate is
a new certificate change, not part of this promotion.

Other live checks:

- HTTP `:80` for a canonical host returns exactly one `308` to
  `https://$host$request_uri` on all four nodes; the HTTPS request itself has
  zero redirects.
- SNI/Host mismatch between two reviewed private hosts returns `444`
  (curl empty reply, error 52) on all four nodes, in both directions.
- `staging-mcp-nession.bestnathan.top` and `mcp-nession.bestnathan.top` are not
  in the private block. Live legacy path through the SLB wildcard remains
  staging `401` / production `404`, unchanged from before the promotion.
- A forged-header request through the SLB
  (`X-Forwarded-For: 203.0.113.7`, `X-Forwarded-Proto: http`,
  `Forwarded: for=203.0.113.7`, `X-Real-IP: 203.0.113.7`) produced Higress
  request `e5f713d7-673b-4906-8f2e-0ff660d03287` with
  `x_forwarded_for=192.168.2.100,10.0.2.180` — the SLB replaced the forged
  client value. A control request sent directly to Higress `:31693` produced
  request `5925d944-2d49-4da5-a2bf-e05d7d293007` with
  `x_forwarded_for=203.0.113.7,10.0.2.180`, proving the log difference comes
  from the SLB block.
- Direct Higress `:31693` with forged `X-Forwarded-Proto: https`:
  private host `200` (no 308), MCP staging `401` (no 308), request
  `45482f06-7264-45d7-a883-9c7a7d4ef8b8`. Scheme is transport-derived; XFP is
  not trusted.

The local matrix produced `200`/zero redirects for the 12 canonical hosts on
every node (the 11 nested legacy names are covered above); the per-endpoint
request IDs retained below come from the HK-origin probe that exercised the
same four private HTTP endpoints (one 200 and one MCP 401 per endpoint):

| Higress endpoint | 200 request ID | 401 MCP request ID |
|---|---|---|
| 192.168.2.86:31693 | `c48faffe-e79f-497b-b269-6273baabbe11` | `73a40bb8-c2f7-495e-a2b7-c114f43a2133` |
| 192.168.2.232:31693 | `f3ff73db-c309-4d12-a572-4865a649f958` | `72c40a37-9990-446a-b476-6c42b9786406` |
| 192.168.2.224:31693 | `6199c472-f918-4739-b66b-e2209c698274` | `d627215f-5455-4f11-be65-b1c632cac89b` |
| 192.168.2.162:31693 | `6d4b0412-a7eb-4324-81c9-eabaf4378d3a` | `c42a8179-197c-45b1-89f9-c634b86835b2` |

Rows follow the sequential probe order (86, 232, 224, 162); the downstream
overlay address differs per node. The same pairs are repeated in the HK section.

## WSS 101 and frames

A browser-style `server.auth` frame followed by `server.info` was sent over
`wss://staging-nession.bestnathan.top/ws` through each node, with ordinary TLS
trust and `Origin: https://staging-nession.bestnathan.top`.

| Node | Handshake | Auth reply | Frames |
|---|---|---|---|
| 192.168.2.162 | `101 Switching Protocols` | `server.auth`, status `success` | `server.info` returned |
| 192.168.2.86 | `101 Switching Protocols` | `server.auth`, status `success` | `server.info` returned |
| 192.168.2.232 | `101 Switching Protocols` | `server.auth`, status `success` | `server.info` returned |
| 192.168.2.224 | `101 Switching Protocols` | `server.auth`, status `success` | `server.info` returned |

Higress logged 101 for all four node paths; request IDs:
`a6784c86-b7e0-4bd3-9509-f9fd957a0ec4`,
`57155423-70a4-4797-8b07-1a13ed35cd4f`,
`4460fcac-7084-4da5-ba38-37bc1688ff75`,
`3dcc0185-b764-4236-8a47-889e6f914dca`
(authority `staging-nession.bestnathan.top`, route
`nession/nession-server-staging`).

## MCP private HTTP candidate

The private HTTP Higress candidate is NodePort `31693` (plaintext HTTP, Host
`staging-mcp-nession.bestnathan.top`). On all four nodes (except where noted):

| Step | Result |
|---|---|
| unauthenticated `initialize` POST | `401`, no redirect |
| authenticated `initialize` POST | `200`, `content-type: text/event-stream`, `Mcp-Session-Id` returned |
| `notifications/initialized` | `202` |
| `tools/list` | `200`, 23 tools; `serverInfo` `nession` `1.1.0` |
| `tools/call` `nession_server_list_agents` (node 192.168.2.86) | `200`, `isError=false`, one agent |

Endpoint request IDs (Higress): `825cefc1-cc9c-4862-b9a4-89aac563300e`
(200 initialize), `c47aa538-07a1-475c-a457-4fb7cec996c8` (200),
`74d90084-5227-40d4-b5fe-bbda26884308` (401 unauthenticated).

SSE beyond 60 seconds: a GET stream on the same candidate held for
`64982 ms` with `200` and `content-type: text/event-stream`, returning the
initial `retry: 3000` and `:` heartbeat comments. Higress request
`d2434a8d-d524-42a1-b2b3-8aadc07b6912`.

HK public path (Cloudflare → HK → private Higress HTTP) independently
authenticated the same endpoint:

| Path | Result | HK request ID |
|---|---|---|
| `https://staging-mcp-nession.bestnathan.top/mcp` unauthenticated | `401`, 0 redirects | `7f6578d829c50b1c2b48d09b07e14205` |
| staging authenticated initialize | `200` | `6042e1a6e29740c87e25e46f912ed365` |
| staging notifications | `202` | `2a83e2349ce0475bdb187d262eb02e01` |
| staging tools/list (23 tools) | `200` | `a26de3ab8ef936b83d8ff96f17052357` |
| `https://mcp-nession.bestnathan.top/mcp` unauthenticated | `401`, 0 redirects | `a0e081d71dc8a3893998e162ff259a87` |
| production authenticated initialize | `200` | `d373e2c722079706e25b75986339eeea` |
| production notifications | `202` | `7b4016e1cd1d41685e4853173d96edd3` |
| production tools/list (23 tools) | `200` | `0480ee38dfae806ddf7efdac9843f8c9` |

## HK direct private ingress, pool and source denial

From HK (`aliyun-hk`, public `8.217.75.103`), direct probes against each
Higress HTTP endpoint:

| Endpoint | Host `staging-nession…` | Host `staging-mcp…` |
|---|---|---|
| 192.168.2.86:31693 | `200` | `401` |
| 192.168.2.232:31693 | `200` | `401` |
| 192.168.2.224:31693 | `200` | `401` |
| 192.168.2.162:31693 | `200` | `401` |

Higress request IDs for the HK-origin 200/401 pairs:
`c48faffe…` / `73a40bb8-c2f7-495e-a2b7-c114f43a2133`,
`f3ff73db…` / `72c40a37-9990-446a-b476-6c42b9786406`,
`6199c472…` / `d627215f-5455-4f11-be65-b1c632cac89b`,
`6d4b0412…` / `c42a8179-197c-45b1-89f9-c634b86835b2`.

The HK `upstream nession_mcp_higress` config lists all four node addresses with
`max_fails=2 fail_timeout=10s` and `keepalive 32`; all four were reachable.
`proxy_next_upstream error timeout`, `tries 2`, `timeout 2s` is set without
`non_idempotent`, so nginx's default non-idempotent rule applies: a POST is not
replayed to the next upstream. No live failure injection was performed; that
remains an owner-gated drill.

Nontrusted-source denial:

- Direct non-Cloudflare requests to the HK origin for both public MCP hosts
  returned `403` (`cf_ray=-`, peer `38.58.103.87`); HK request IDs
  `a57b71b7ab8b5974ed53dfd21003cac2` and
  `ca7fd3ae0d2a16db00946c0221611176`.
- Direct requests for private Nession hosts to the HK origin returned the
  configured `444` (curl empty reply, error 52 / HTTP/2 stream error 92).
- The HK config's 23-host private `server` block is an unconditional
  `return 444`; only the two MCP `server` blocks have Cloudflare source ACLs,
  `Host`/SNI equality checks (`421` on mismatch), and the private HTTP upstream.

## HK certificates

| Property | Staging HK | Production HK | SLB wildcard |
|---|---|---|---|
| Certificate | `hk-gateway-tls/hk-nession-public` | `hk-gateway-tls/hk-nession-production-public` | `slb/bestnathan-wildcard` |
| Ready | True | True | True |
| SAN | `staging-mcp-nession.bestnathan.top` | `mcp-nession.bestnathan.top` | `*.bestnathan.top` |
| Serial | `05D4F65195A9C9E5E21EFADDA984718041DA` | `052D916FA35E0F43A534E15CC808E20D3EA0` | `069F7B1E8B50D8D2B055F9DF6BABD3B06321` |
| notAfter | 2027-02-26T13:51:21Z | 2027-02-27T03:14:18Z | 2027-02-26T03:40:27Z |
| renewalTime | 2027-01-27T13:51:21Z | 2027-01-28T03:14:18Z | 2027-01-27T03:40:27Z |
| Public-key sha256 | `640adaea813039388f9ce9f4a2fab64818039682ecf98386786a889935a7e5f3` | `eaabb568d0b541add05cdb0ea9e5b8a78c700984b90ac285b2058834fbd6c7da` | `ee5c75c0d02cd048ab2e7edebdb6207781c2de2f27a645140a5819ec10f3339f` |
| Chain | `openssl verify` OK; served chain verify 0 | `openssl verify` OK | unchanged |

All three public-key fingerprints are distinct. The HK served serials equal
the Secret serials for both hosts. The HK L7 config is
`sha256 e54b02f3f031a6f3e86425c2e0060617e5bb04f10b78cd873ac2cf3c990df932`,
`nginx -t` succeeds, and the staging/production listeners read
`/etc/nginx/tls/hk-public-gateway{,-production}/current/`.

Restricted delivery was exercised with short-lived, token-only Kubernetes API
requests (the token itself was never printed or stored in Git):

| Reader | Allowed Secret | Other HK Secret | List Secrets |
|---|---|---|---|
| `hk-cert-reader` | `200` | `403` | `403` |
| `hk-production-cert-reader` | `200` | `403` | `403` |

HK installation layout and rollback readiness:

- `/etc/nginx/tls/hk-public-gateway/current` and
  `/etc/nginx/tls/hk-public-gateway-production/current` are atomic symlinks
  into release directories named by serial, key fingerprint and config hash.
- `installed.json` records host, serial, notAfter, certificate sha256 and
  public-key sha256; the recorded key fingerprints match the table above.
- Only the current release exists for each host. No previous generation is
  retained locally, and no rollback was exercised. A rollback would re-deliver
  a previously verified generation or revert the HK vhost; this is an
  owner-gated drill.

## Unrelated sites and nhome.local

Probed on all four SLB nodes; statuses were identical on every node:

| Host | Status |
|---|---|
| `argocd.bestnathan.top` | 200 |
| `coder.bestnathan.top` | 200 |
| `emqx.bestnathan.top` | 200 |
| `grafana.nhome.local` | 302 |
| `prometheus.nhome.local` | 302 |
| `console.minio.nhome.local` | 200 |
| `nession.nhome.local` | 200 |

The legacy `*.bestnathan.top` block is unchanged in the repository and still
uses the Higress `:443` TLS hop. The canary alias
`staging-canary-nession.bestnathan.top` no longer has an exact private block;
directly against the SLB it now falls through to the legacy wildcard and
returns `Welcome to Higress!` (200). It is retained only as the documented
rollback rendering and is still denied by the legacy router.

## Rollback

- nitops: render `--mode canary` (or revert the ConfigMap commit) and let the
  fixed sidecar validate/reload; no certificate, DNS or legacy-router change.
- HK: atomic release symlink plus `installed.json`; rollback not exercised.
- #4588 Origin CA / legacy ingress TLS retirement remains blocked on the
  cross-repository `noRemainingConsumer` receipt.

## Residual findings

1. Eleven nested legacy hostnames route correctly but are not covered by the
   current `*.bestnathan.top` SAN, so ordinary-trust clients fail (curl 60).
   The 12 canonical first-level hosts pass. Hostname retirement belongs to
   #4588; retaining nested names would need a separately scoped certificate.
2. Higress L4 exact-source policy (per-virtual-host RBAC with
   `direct_remote_ip`) is still not wired. NodePort clients and hostNetwork
   workloads share the node SNAT identity, so the private boundary is the
   LAN/VPN and the SLB exact-host/header policy, not a Higress IP allowlist.
   No global trusted-hop or XFF change was made.
3. HK failure injection was not performed; all four configured endpoints were
   reachable and the no-`non_idempotent` POST rule was verified from config.
4. HK renewal drill and rollback were not exercised; renewal dates are in
   January 2027.
5. An unrelated query-string credential probe appeared in the Higress access
   log during the window; its value is omitted here. This is a Nession/MCP
   `allow_query_token`/log-policy concern, not the SLB private block. The HK
   gateway logs `$uri` and did not record a query token for the probes above.

## Sanitization

No bearer tokens, Secret data, private keys, sealed payloads or Cloudflare
credentials are reproduced. Certificate material is limited to public serials,
SANs, validity and public-key SHA-256 fingerprints. The one literal client
address shown (`192.168.2.100`) is a LAN probe source; internal node and service
addresses are already part of the repository inventory.
