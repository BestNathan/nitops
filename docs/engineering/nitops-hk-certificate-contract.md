# HK public SAN certificate contract

Status: both certificates are issued and Ready; the HK consumer has installed
them and serves the expected serials. Restricted token-only delivery was
verified. Renewal and rollback drills remain owner-gated **Pending**. Parent:
BestNathan/nession#4719. Child: nitops#17.

The SLB wildcard lifecycle from nitops#2 is unchanged. This contract adds
narrowly scoped public certificates for the HK public entrance: one for the
staging MCP host and, under the separately approved production public activation
(BestNathan/nession#4751, linked from #4529/#4719), a second one whose SAN is
only `mcp-nession.bestnathan.top`. Every key is distinct: the LAN wildcard
private key is never copied to the public host, and the production HK key is
distinct from both the staging HK key and the wildcard.

## Ownership split

| Concern | Owner | Record |
|---|---|---|
| Issuance, renewal, Secret, delivery access policy | nitops | this document, `components/cert-manager/hk-gateway-tls/` |
| Installation, TLS listener, runtime consumer | nsible / HK | nsible#1; consumer must verify and reload atomically |
| Public hostname, enabled/path policy | Nession | `gateway-policy.fixture.json` |
| Cloudflare origin record | operator-protected config | `CLOUDFLARE_ORIGIN_IPV4`; never checked in |

No second certificate controller or issuer is introduced. Nession owns no
Certificate/Issuer and writes no competing TLS Secret.

## Certificates

`components/cert-manager/hk-gateway-tls/certificate-hk-nession-public.yaml`:

- namespace `hk-gateway-tls`, name `hk-nession-public`;
- Secret `hk-nession-public-tls` (distinct from `slb/bestnathan-top-tls`);
- `ClusterIssuer letsencrypt-production` (existing DNS-01 Cloudflare solver);
- one DNS SAN: `staging-mcp-nession.bestnathan.top` — no wildcard;
- `duration: 2160h`, `renewBefore: 720h` (renewal starts 30 days before expiry),
  `privateKey.rotationPolicy: Always` (new key on every renewal).

`components/cert-manager/hk-gateway-tls/certificate-hk-nession-production-public.yaml`:

- namespace `hk-gateway-tls`, name `hk-nession-production-public`;
- Secret `hk-nession-production-public-tls` (distinct from
  `hk-nession-public-tls` and `slb/bestnathan-top-tls`);
- same issuer, `duration: 2160h`, `renewBefore: 720h` and
  `privateKey.rotationPolicy: Always`;
- one DNS SAN: `mcp-nession.bestnathan.top` — no wildcard, no other host.
  The activation approval is Nession#4751; the certificate is not a general
  wildcard or multi-host certificate.

The namespace, RBAC objects and Certificates carry sync waves `-10`, `10` and
`20`, after the cert-manager CRDs/controller and before the fail-closed webhook.
Each Certificate is the only writer of its own Secret.

## Live readback — 2026-11-29

| Property | Staging HK | Production HK | SLB wildcard |
|---|---|---|---|
| Ready / revision | True / 1 | True / 1 | True / 3 |
| SAN | `staging-mcp-nession.bestnathan.top` | `mcp-nession.bestnathan.top` | `*.bestnathan.top` |
| Serial | `05D4F65195A9C9E5E21EFADDA984718041DA` | `052D916FA35E0F43A534E15CC808E20D3EA0` | `069F7B1E8B50D8D2B055F9DF6BABD3B06321` |
| notAfter | 2027-02-26T13:51:21Z | 2027-02-27T03:14:18Z | 2027-02-26T03:40:27Z |
| renewalTime | 2027-01-27T13:51:21Z | 2027-01-28T03:14:18Z | 2027-01-27T03:40:27Z |
| Public-key sha256 | `640adaea813039388f9ce9f4a2fab64818039682ecf98386786a889935a7e5f3` | `eaabb568d0b541add05cdb0ea9e5b8a78c700984b90ac285b2058834fbd6c7da` | `ee5c75c0d02cd048ab2e7edebdb6207781c2de2f27a645140a5819ec10f3339f` |

The three public keys are distinct. Both HK served certificates matched their
Secret serials under ordinary trust and the fullchain verified with
`openssl verify`. Short-lived token-only API requests returned `200` for the
intended Secret and `403` for the other HK Secret and for Secret listing, for
both reader identities. HK stores each certificate in an atomic
serial/key/config-named release directory with a `current` symlink and an
`installed.json` (certificate and public-key sha256, serial, notAfter). Only the
current release exists per host, and no rollback was exercised. Full details and
request IDs are in the promotion readback:
`docs/engineering/inventory/2026-11-29-slb-higress-full-promotion.md`.

## Restricted delivery identities

`hk-gateway-tls/hk-cert-reader`:

- ServiceAccount, Role and RoleBinding in `hk-gateway-tls`;
- the Role grants only `get` on `secrets`, and only `resourceNames:
  ["hk-nession-public-tls"]`.

`hk-gateway-tls/hk-production-cert-reader`:

- ServiceAccount, Role and RoleBinding in `hk-gateway-tls`;
- the Role grants only `get` on `secrets`, and only `resourceNames:
  ["hk-nession-production-public-tls"]`;
- the identity cannot read the staging HK Secret, the SLB wildcard or any other
  Secret.

A bearer token is **not** stored in Git. Mint it at delivery time, over the
protected VPN path, and record only the delivery identity and certificate
serial/fingerprint — never the token:

```sh
# Preferred: short-lived token (re-mint per delivery window).
kubectl -n hk-gateway-tls create token hk-cert-reader --duration=24h
# Production host delivery uses its own restricted identity (#4751).
kubectl -n hk-gateway-tls create token hk-production-cert-reader --duration=24h

# Only if automation requires a stable in-cluster credential: create a
# service-account-token Secret (the router-cert-reader pattern) and rotate it
# on a defined schedule.
kubectl apply -f - <<'YAML'
apiVersion: v1
kind: Secret
metadata:
  name: hk-cert-reader-token
  namespace: hk-gateway-tls
  annotations:
    kubernetes.io/service-account.name: hk-cert-reader
type: kubernetes.io/service-account-token
YAML
```

The cluster API is LAN/VPN-only (the router forwards only 80/443). Revoke a
token by deleting the token Secret (long-lived) or letting the short-lived token
expire; rotate the delivery identity by deleting/recreating the token and
recording the new identity. The certificate Secret itself is renewed by
cert-manager and never exported outside the VPN.

## Consumer verification gate

Run on the HK side (or an authorized operator) after fetching the Secret:

```sh
python3 scripts/cert_manager/verify_hk_cert.py \
  --cert tls.crt --key tls.key \
  --ca-bundle /etc/ssl/certs/ca-certificates.crt \
  --expected-host staging-mcp-nession.bestnathan.top \
  --slb-cert /path/to/slb-wildcard.crt \
  --workflow <authenticated-workflow> --run-id <run-id> --pretty

# Production host (#4751): same verifier with the production SAN.
python3 scripts/cert_manager/verify_hk_cert.py \
  --cert tls.crt --key tls.key \
  --ca-bundle /etc/ssl/certs/ca-certificates.crt \
  --expected-host mcp-nession.bestnathan.top \
  --slb-cert /path/to/slb-wildcard.crt \
  --workflow <authenticated-workflow> --run-id <run-id> --pretty
```

The HK consumer (`nsible scripts/hk_gateway/install_cert.py
--forbidden-key-sha256 ...`) additionally rejects the staging HK public-key
fingerprint for the production target, so the two public hosts can never share
a key.

The verifier enforces: fullchain, exactly one DNS SAN equal to the expected host
and not a wildcard, chain trust against the CA bundle, certificate/key match,
remaining validity of at least 30 days, a distinct public key from the SLB
wildcard, and no key material in output. It emits the sanitized `tls.hk` block
consumed by `gateway-rollout.mjs`:

```json
{
  "owner": "nitops",
  "san": ["staging-mcp-nession.bestnathan.top"],
  "serial": "<hex>",
  "notAfter": "<openssl enddate>",
  "chainVerified": true,
  "publiclyTrusted": true,
  "keyDistinctFromSlb": true,
  "readback": {"workflow": "<workflow>", "runId": 12345}
}
```

Failure is a hard stop: the HK consumer keeps the previous verified generation.

## Rotation, reload and rollback (HK side)

The consumer owns installation. The reference pattern is the router
`cert_sync.py` flow:

1. fetch `tls.crt`/`tls.key` and stage a candidate generation;
2. verify with `verify_hk_cert.py` (including chain, SAN, key match, 30-day
   validity) before touching the live path;
3. atomically switch the current symlink, run the L7 config test, reload;
4. probe the served certificate serial with the expected SNI and normal trust;
5. on any failure, switch back to the previous generation and reload;
6. prune old generations, keep the previous one for rollback.

The consumer must not restart the VPN/gost path for a certificate change
(separate approved maintenance only), and must not copy the SLB wildcard key.

## Monitoring

`components/observability/prometheus/configmap-rules.yaml` adds group
`cert-manager-hk` for `hk-nession-public`:

- `HkPublicCertificateNotReady` — Ready condition != True for 5m (critical);
- `HkPublicCertificateExpiring` — inside 21 days for 15m (warning; renewal
  starts at 30 days, leaving ~9 days to intervene);
- `HkPublicCertificateMetricsAbsent` — cert-manager metric absent for 5m
  (critical).

Extending the ready/expiry/absent rules to
`hk-nession-production-public` is a separate reviewed follow-up so this
activation does not roll the unrelated Prometheus workload merely to add an
alert. Until then, the production certificate is monitored by the HK consumer
status checks and the operator readback below.

The existing `CertManagerScrapeDown` and `CertManagerSyncErrors` cover the
controller. The HK-side served-certificate probe is nsible-owned; it should
probe SNI + normal trust and alert on serve failure or expiry, mirroring
`LanSlbTlsProbeFailed`/`LanSlbCertificateExpiring`.

## Checklist and readback status

1. **Issue and read back the certificate** — done for both Certificates:
   Ready True with the serials and renewal times in the table above.
2. **Mint and deliver a token** — done with short-lived, token-only requests:
   each reader fetched only its intended Secret (`200`) and received `403` for
   the other HK Secret and Secret listing. Tokens were not recorded.
3. **HK installation** (nsible#1) — done: both HK listeners serve the expected
   serial under ordinary trust, the chain verifies, `nginx -t` succeeds, and
   the release directories plus `current` symlinks are in place. The HK public
   ACL and Host/SNI checks remain nsible-owned.
4. **Record the receipt** — the nitops-side values (`keyDistinctFromSlb=true`
   and the unchanged `*.bestnathan.top` SLB SAN) are in the 2026-11-29
   promotion readback. The parent `4719-parallel-cutover-readback.json` receipt
   is owner-owned and was part of the closed parent acceptance.
5. **Rotation drill** — pending/owner-gated. Renewal is scheduled for
   2027-01-27 (staging) and 2027-01-28 (production); no renewal was triggered.
6. **Production public activation (#4751)** — done under the separate owner
   approval: the production certificate is Ready and served on HK, its reader
   identity delivered only the production Secret, and the protected Cloudflare
   plan/apply/ssl-apply and HK vhost apply were owner-run. The staging
   certificate, its SAN and its delivery path are unchanged. Extending the
   Prometheus `cert-manager-hk` rules to the production Certificate remains a
   separate reviewed follow-up.
