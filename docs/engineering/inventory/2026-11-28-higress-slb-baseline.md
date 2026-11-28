# Higress/SLB baseline inventory — 2026-11-28

Read-only baseline for nitops#17 (parent BestNathan/nession#4719). No cluster,
router, DNS or certificate mutation was performed. Commands used: `kubectl get`,
`kubectl describe`, read-only `kubectl exec` against the Envoy admin API and
`nginx -T`, read-only SSH to the router, and LAN HTTP(S) probes. Secret data and
key material were never read into this document.

- Source: live cluster `home-k8s`, collected 2026-11-28 21:33–21:40 CST.
- Reviewed Nession contract: `BestNathan/nession@378794ddf00f61b28563a9068f89ed69c5369fa6`,
  `scripts/ci/site-registry/gateway-policy.fixture.json` sha256
  `6bd5834915dba08f409272643a14e00659106416a334e960d586ae2aee3825b3`.
- gitops main baseline for cutover receipts: see the parent issue; this document
  only records the nitops-owned data plane.

## Nodes and placement

| Node | Role | Arch/OS | SLB pod | Higress gateway |
|---|---|---|---|---|
| k8s-master | control-plane | amd64/Ubuntu 22.04 | yes (hostNetwork) | no |
| k8s-worker1 | worker | amd64/Ubuntu 22.04 | yes (hostNetwork) | no |
| k8s-worker2 | worker | amd64/Ubuntu 22.04 | yes (hostNetwork) | yes |
| rock-5b-plus | worker | arm64/Armbian 25.5.1 | yes (hostNetwork) | yes |

The SLB DaemonSet tolerates the control-plane taint and runs on all four nodes.
Higress runs two gateway replicas (one on the arm64 node). A single node failure
therefore leaves one gateway endpoint; see the upstream contract.

## Higress 2.2.0 — effective Envoy configuration

Service `higress-system/higress-gateway`: `NodePort`, `http 80:31693`,
`https 443:32077`, `externalTrafficPolicy: Cluster`.

Envoy admin `config_dump` (pod `higress-gateway-5f8bdbfd84-rjmx2`) showed:

- HTTP connection manager: `use_remote_address: true`, no
  `xff_num_trusted_hops` (defaults to 0), no original-IP detection extension,
  no scheme-header override, `stream_idle_timeout: 180s`, `request_timeout`
  unset, `normalize_path: true`.
- `higress-config`: `downstream.idleTimeout: 180`, `downstream.routeTimeout: 0`,
  `upstream.idleTimeout: 10`.
- Listener `0.0.0.0:80` is plaintext. Listener `0.0.0.0:443` has six filter
  chains: five SNI-specific chains (`main.openclaw.nhome.local`,
  `staging-mcp-nession.bestnathan.top`, `argocd.bestnathan.top`,
  `argocd.nhome.local`, `dhr.openclaw.local`) plus a default chain.
- The 443 default chain selects a scoped route by `local_port + host`. A host
  with no 443 route falls through to `higress-rds-443.*`, which routes to
  `higress-console`. This is observable: `staging-nession.bestnathan.top` over
  TLS (SNI) through the SLB `:443` vhost, or through Higress NodePort `:32077`,
  returns `<title>Welcome to Higress!</title>` instead of the Nession app. The
  same host over plaintext `:80` (SLB catch-all or Higress `:31693`) returns
  `<title>Nession - Distributed tmux Agent</title>`.
- The 23 Nession private hosts all return HTTP 200 on Higress `:31693` with
  forced Host. Their ingress routes exist only on port 80; none carries an
  ingress TLS block.

### MCP staging legacy TLS

`nession/nession-mcp-staging` currently has:

- `higress.io/ssl-redirect: "true"` and a `tls` block;
- `secretName: nession-mcp-staging-tls`, a SealedSecret whose certificate is
  `Cloudflare Origin CA` for `staging-mcp-nession.bestnathan.top`
  (serial `3DBF5B141E7E47679217884D543A7282F67A4A6E`, notAfter 2027-11-19);
- `higress.io/upstream-read-timeout: "86400"`.

The HTTP virtual host for this host is a `308` redirect with
`scheme_redirect: https` on the exact `/mcp` path. An HTTP hop into Higress for
this host therefore loops until the Nession/GitOps ingress removes the TLS block
or the `ssl-redirect` annotation. This is the #4588 merge-order dependency that
reverted nitops PR #15; this issue keeps the legacy TLS path and excludes the
public MCP host from the SLB private allowlist.

### Source address / SNAT model

- kube-proxy ConfigMap: `mode: ""` (iptables default), service CIDR unchanged.
- CNI: Cilium 1.18.5, `tunnel: vxlan`, `enable-ipv4-masquerade: true`,
  `kube-proxy-replacement: false`.
- A request from the SLB pod to the Higress ClusterIP appeared at Higress as
  `downstream_remote_address = 10.0.2.180` (the originating node's overlay
  identity), not `192.168.2.86`. The access log XFF was
  `<client>,10.0.2.180`; the SLB appended the real client and Envoy appended the
  immediate SNAT peer.
- A NodePort probe from the LAN appeared with the same node-overlay source.

Consequence: an IP allowlist at Higress cannot distinguish the SLB from other
hostNetwork workloads or from NodePort clients; the node overlay address is the
effective source. Enforcement must combine router/firewall closure of the
NodePorts, SLB exact-host/header policy, and a scoped gateway policy. Do not turn
on a global trusted-hop or XFF setting.

## SLB — current state

- DaemonSet `slb/nginx-proxy`, 4/4 ready on all nodes, `hostNetwork: true`,
  ports `80/443`. Image `nginx@sha256:2f4e1019…` (nginx 1.29.3).
- The `cert-reloader` sidecar validates the managed wildcard fullchain, swaps an
  atomic generation symlink, runs `nginx -t`, reloads, probes the served serial,
  and rolls back on mismatch. It does **not** react to site ConfigMap edits.
- Managed wildcard `Certificate slb/bestnathan-wildcard` is Ready; Secret
  `slb/bestnathan-top-tls`; serial
  `069F7B1E8B50D8D2B055F9DF6BABD3B06321`, notBefore 2026-11-28 03:40 UTC,
  notAfter 2027-02-26 03:40 UTC, SAN `*.bestnathan.top`, issuer Let's Encrypt
  `YR2`. Unchanged by this issue.
- Legacy `*.bestnathan.top` vhost proxies to
  `https://higress-gateway…:443` with `proxy_ssl_server_name on`,
  `proxy_ssl_name $host`, `proxy_ssl_verify off`, and sets
  `X-Forwarded-Proto https`. It is the only path that currently reaches the
  MCP-staging 443 route and it is also the path that serves the Higress console
  for the 23 private hosts (see above).

## Router (192.168.2.106) — legacy public path

Docker nginx (`nginx-proxy`) binds only `80` and `443`; NodePorts 31693/32077 are
not forwarded publicly. For Nession it applies:

- `mcp-nession.bestnathan.top` and `staging-mcp-nession.bestnathan.top`:
  Cloudflare IPv4 allowlist, HTTP `308` to HTTPS, exact `location = /mcp`,
  SNI/Host consistency check (`444` on mismatch), verified HTTPS upstream to an
  SLB node `:443`.
- `nession.bestnathan.top`, `*.nession.bestnathan.top`, and the
  `*-nession.bestnathan.top` regex: `return 444`.
- Other public apps have independent router configs; they are unrelated and were
  not changed.

A probe from a non-Cloudflare source to the router MCP host returned `403`
(expected, allowlist); MCP through the SLB directly returned `401` (auth
required), confirming the legacy path is live.

## TLS / redirect consumers observed

- Ingresses with a TLS block: `argocd` (`argocd-tls`), `nession-mcp-staging`
  (Cloudflare Origin CA), `openclaw` main and `dhr` (unrelated tenants).
- All other Nession hosts are port-80-only. 23/23 returned 200 over the Higress
  HTTP NodePort; the MCP staging HTTP route returned `308`.
- `nhome.local` continues to terminate on the SLB with the NFS `nhome` cert and
  proxy over HTTP; unchanged.

## WebSocket / SSE baseline

- A generic WebSocket upgrade to `mqtt.bestnathan.top` through the legacy SLB
  returned `400` from nginx on both the :80 and :443 paths; a valid WSS probe
  needs the MQTT subprotocol and endpoint, so WSS 101/frames is **Pending** in
  the operational gate.
- No Nession SSE endpoint was identified for a live >60s probe. The defaults
  that matter are: SLB nginx `proxy_read_timeout` 60s (would cut SSE),
  `proxy_buffering` on by default, and Higress `stream_idle_timeout: 180s`.
  The canary block sets 3600s read/send, buffering off, and requires heartbeats
  below 150s (see the contract). Live evidence remains Pending.

## Sanitization

No private keys, Secret `data`, API tokens, Cloudflare credentials or sealed
payloads are reproduced here. A single LAN client address was observed in an
access-log XFF sample and is shown as `<client>` in this record.
