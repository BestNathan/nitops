# HK public SAN certificate contract

Status: certificate/RBAC manifests and the delivery verifier are in the repo;
actual issuance, token delivery and HK installation are **Pending** operator
actions. Parent: BestNathan/nession#4719. Child: nitops#17.

The SLB wildcard lifecycle from nitops#2 is unchanged. This contract adds a
second, narrowly scoped public certificate for the HK public entrance. The two
keys are distinct: the LAN wildcard private key is never copied to the public
host.

## Ownership split

| Concern | Owner | Record |
|---|---|---|
| Issuance, renewal, Secret, delivery access policy | nitops | this document, `components/cert-manager/hk-gateway-tls/` |
| Installation, TLS listener, runtime consumer | nsible / HK | nsible#1; consumer must verify and reload atomically |
| Public hostname, enabled/path policy | Nession | `gateway-policy.fixture.json` |
| Cloudflare origin record | operator-protected config | `CLOUDFLARE_ORIGIN_IPV4`; never checked in |

No second certificate controller or issuer is introduced. Nession owns no
Certificate/Issuer and writes no competing TLS Secret.

## Certificate

`components/cert-manager/hk-gateway-tls/certificate-hk-nession-public.yaml`:

- namespace `hk-gateway-tls`, name `hk-nession-public`;
- Secret `hk-nession-public-tls` (distinct from `slb/bestnathan-top-tls`);
- `ClusterIssuer letsencrypt-production` (existing DNS-01 Cloudflare solver);
- one DNS SAN: `staging-mcp-nession.bestnathan.top` — no wildcard, no production
  MCP host while #4529 remains dormant. Adding `mcp-nession.bestnathan.top`
  requires a separately reviewed Certificate change after production activation
  approval;
- `duration: 2160h`, `renewBefore: 720h` (renewal starts 30 days before expiry),
  `privateKey.rotationPolicy: Always` (new key on every renewal).

The namespace, RBAC objects and Certificate carry sync waves `-10`, `10` and
`20`, after the cert-manager CRDs/controller and before the fail-closed webhook.
The Certificate is the only writer of `hk-nession-public-tls`.

## Restricted delivery identity

`hk-gateway-tls/hk-cert-reader`:

- ServiceAccount, Role and RoleBinding in `hk-gateway-tls`;
- the Role grants only `get` on `secrets`, and only `resourceNames:
  ["hk-nession-public-tls"]`;
- the identity cannot read the SLB wildcard or any other Secret.

A bearer token is **not** stored in Git. Mint it at delivery time, over the
protected VPN path, and record only the delivery identity and certificate
serial/fingerprint — never the token:

```sh
# Preferred: short-lived token (re-mint per delivery window).
kubectl -n hk-gateway-tls create token hk-cert-reader --duration=24h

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
```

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
`cert-manager-hk`:

- `HkPublicCertificateNotReady` — Ready condition != True for 5m (critical);
- `HkPublicCertificateExpiring` — inside 21 days for 15m (warning; renewal
  starts at 30 days, leaving ~9 days to intervene);
- `HkPublicCertificateMetricsAbsent` — cert-manager metric absent for 5m
  (critical).

The existing `CertManagerScrapeDown` and `CertManagerSyncErrors` cover the
controller. The HK-side served-certificate probe is nsible-owned; it should
probe SNI + normal trust and alert on serve failure or expiry, mirroring
`LanSlbTlsProbeFailed`/`LanSlbCertificateExpiring`.

## Pending checklist

1. **Issue and read back the certificate** (after the approved merge/sync):
   `kubectl -n hk-gateway-tls get certificate hk-nession-public -o
   jsonpath='{.status.conditions}'` → Ready True; read the Secret leaf serial
   and expiry without printing key material.
2. **Mint and deliver a token** over VPN; record the delivery identity
   (SA name/UID), date and certificate serial. Never record the token.
3. **HK installation** (nsible#1): TLS listener with this SAN, fullchain,
   ordinary trust, atomic reload, served-serial readback. The HK public ACL and
   Host/SNI consistency checks remain nsible-owned.
4. **Record the receipt** `tls.hk` block from the verifier in the parent
   `4719-parallel-cutover-readback.json`; `tls.hk.keyDistinctFromSlb` must be
   true and `tls.slb.san` must still include `*.bestnathan.top`.
5. **Rotation drill:** wait for or trigger a renewal in a controlled window,
   verify the new serial is served, and record rollback readiness. Do not
   delete the wildcard Secret or the legacy Origin CA consumer.
6. **Keep production MCP dormant** until #4529 is separately approved; do not
   add `mcp-nession.bestnathan.top` to this Certificate before that.
