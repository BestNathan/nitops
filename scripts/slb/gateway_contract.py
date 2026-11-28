#!/usr/bin/env python3
"""Render and validate the nitops SLB -> Higress trusted HTTP contract.

The reviewed interface fixture is components/slb/nession-http/policy.json. It
is derived from the Nession parallel-gateway policy pinned to an exact
Nession revision (see docs/engineering/nitops-trusted-gateway-contract.md).

The checked-in ConfigMap is generated from the fixture; `check` fails on drift.
Rendering is deterministic and never contacts a cluster or provider.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = ROOT / "components/slb/nession-http/policy.json"
CONFIGMAP_PATH = ROOT / "components/slb/nginx-proxy/configmap-nession-http.yaml"
CONFIGMAP_NAME = "nginx-sites-nession"
CONFIGMAP_KEY = "10-nession-http.conf"
CONFIGMAP_NAMESPACE = "slb"
UPSTREAM_SERVICE = "higress-gateway.higress-system.svc.cluster.local"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
FQDN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
URL_VALUE = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)

REQUIRED_HEADERS = {
    "host": "exact-target",
    "xRealIp": "remote-addr",
    "xForwardedFor": "remote-addr-only",
    "xForwardedProto": "https",
    "xForwardedHost": "exact-target",
    "xForwardedPort": "443",
    "forwarded": "drop",
    "upgrade": "map-upgrade",
}
REQUIRED_TRUST = {
    "model": "slb-hostnetwork-node",
    "approvedProxySourcesRef": "SLB_NODE_SET",
    "higressUseRemoteAddress": True,
    "higressXffNumTrustedHops": 0,
    "higressSchemeSource": "transport-tls",
    "higressXfpTrust": "ignored",
    "nodePortPublicExposure": "prohibited",
    "residualRisk": "nodeport-and-hostnetwork-share-node-snat-identity",
}
REQUIRED_DENY = {
    "wildcardServerName": "reject",
    "unknownHost": "fallthrough-legacy-default",
    "hostSniMismatch": "reject",
    "httpsUpstreamForMigratedHosts": "reject",
    "clientSuppliedForwardingHeaders": "drop",
    "publicHostOnPrivateEntrypoint": "reject",
    "disabledHostOnPrivateEntrypoint": "reject",
}


class PolicyError(Exception):
    pass


def fail(invariant, detail=None):
    raise PolicyError("SLB/Higress trust policy invariant violated: " + invariant +
                      (" (" + str(detail) + ")" if detail else ""))


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_policy(path=None):
    target = Path(path) if path else POLICY_PATH
    return json.loads(target.read_text(encoding="utf-8"))


def _check_host_list(policy, key, expected_count=None):
    hosts = policy.get(key)
    if not isinstance(hosts, list) or not hosts:
        fail("host-list", key)
    if hosts != sorted(hosts):
        fail("host-order", key + " must be sorted")
    if len(set(hosts)) != len(hosts):
        fail("host-duplicate", key)
    for host in hosts:
        if not isinstance(host, str) or not host:
            fail("host-fqdn", key + ":" + str(host))
        if "*" in host:
            fail("wildcard-authorization", key + ":" + host)
        if not FQDN.match(host):
            fail("host-fqdn", key + ":" + str(host))
    if expected_count is not None and len(hosts) != expected_count:
        fail("host-count", key + " must contain " + str(expected_count) + " hosts")
    return hosts


def validate_policy(policy, nession_dir=None):
    if not isinstance(policy, dict):
        fail("policy-object")
    if policy.get("kind") != "nitops-slb-higress-trust-policy":
        fail("policy-kind")
    if policy.get("version") != 1:
        fail("policy-version")
    if policy.get("issue") != 17:
        fail("policy-issue")

    source = policy.get("source") or {}
    if source.get("repository") != "BestNathan/nession":
        fail("source-repository")
    if source.get("policyPath") != "scripts/ci/site-registry/gateway-policy.fixture.json":
        fail("source-path")
    if not HEX40.match(str(source.get("revision", ""))):
        fail("source-revision", "an exact 40-hex reviewed revision is required")
    if source.get("revisionRequirement") != "exact-40-hex-at-consumption":
        fail("source-revision-policy")
    for key in ("policySha256", "registryHash"):
        if not HEX64.match(str(source.get(key, ""))):
            fail("source-hash", key)

    entry = policy.get("entrypoint") or {}
    if entry.get("id") != "private-slb" or entry.get("trustBoundary") != "lan-vpn":
        fail("entrypoint-identity")
    if entry.get("tlsTerminator") != "slb":
        fail("tls-terminator")
    if entry.get("certificateRef") != "wildcard-cert-manager":
        fail("certificate-reference")
    upstream = entry.get("upstream") or {}
    if (upstream.get("service") != UPSTREAM_SERVICE or
            upstream.get("protocol") != "http" or upstream.get("port") != 80 or
            upstream.get("tls") is not False or
            upstream.get("exposure") != "private-upstream"):
        fail("higress-tls-dependency", "the private entrypoint must use HTTP :80")

    mode = policy.get("mode")
    if mode not in ("canary", "full"):
        fail("mode", mode)
    host_count = policy.get("hostCount")
    private_hosts = _check_host_list(policy, "privateHosts", host_count)
    public_hosts = _check_host_list(policy, "publicHosts")
    disabled_hosts = _check_host_list(policy, "disabledPublicHosts")
    overlap = set(private_hosts) & (set(public_hosts) | set(disabled_hosts))
    if overlap:
        fail("public-host-on-private-entrypoint", sorted(overlap))

    canary = policy.get("canary") or {}
    canary_host = canary.get("host")
    if not isinstance(canary_host, str) or not FQDN.match(canary_host) or "*" in canary_host:
        fail("canary-host", canary_host)
    if canary_host in private_hosts or canary_host in public_hosts or canary_host in disabled_hosts:
        fail("canary-host-collision", canary_host)
    if canary.get("targetHost") not in private_hosts:
        fail("canary-target", "must be a reviewed private host")
    if canary.get("publishedDns") is not False:
        fail("canary-dns", "the canary host must not be published")
    if canary.get("routerPolicy") != "deny":
        fail("canary-router-policy", "the legacy router must deny the canary host")

    if policy.get("headers") != REQUIRED_HEADERS:
        fail("header-contract")
    if policy.get("trustedSource") != REQUIRED_TRUST:
        fail("trusted-source-contract")
    if policy.get("deny") != REQUIRED_DENY:
        fail("deny-contract")

    streaming = policy.get("streaming") or {}
    expected_stream = {
        "proxyHttpVersion": "1.1",
        "proxyReadTimeoutSeconds": 3600,
        "proxySendTimeoutSeconds": 3600,
        "proxyBuffering": False,
        "proxyCache": False,
        "proxySocketKeepalive": True,
        "higressStreamIdleTimeoutSeconds": 180,
        "requiredHeartbeatMaxSeconds": 150,
        "recommendedHeartbeatSeconds": 20,
    }
    if streaming != expected_stream:
        fail("streaming-contract")
    if streaming["requiredHeartbeatMaxSeconds"] >= streaming["higressStreamIdleTimeoutSeconds"]:
        fail("streaming-heartbeat", "heartbeat must stay inside the Higress stream idle timeout")

    serialized = json.dumps(policy)
    if IPV4.search(serialized):
        fail("literal-address", "policy must use symbolic source references")
    if URL_VALUE.search(serialized):
        fail("literal-url", "policy must not embed provider URLs")

    if nession_dir:
        check_nession_source(policy, Path(nession_dir))
    return True


def check_nession_source(policy, root):
    root = Path(root)
    fixture_path = root / "scripts/ci/site-registry/gateway-policy.fixture.json"
    registry_path = root / "scripts/ci/site-registry/registry.json"
    if not fixture_path.exists() or not registry_path.exists():
        fail("nession-source-missing", root)
    fixture_bytes = fixture_path.read_bytes()
    if hashlib.sha256(fixture_bytes).hexdigest() != policy["source"]["policySha256"]:
        fail("nession-policy-sha")
    fixture = json.loads(fixture_bytes)
    if fixture.get("source", {}).get("registryHash") != policy["source"]["registryHash"]:
        fail("nession-registry-hash")
    private = sorted(fixture["entrypoints"]["private"]["enabledHosts"])
    if private != policy["privateHosts"]:
        fail("nession-private-hosts", sorted(set(private) ^ set(policy["privateHosts"])))
    public = sorted(route["host"] for route in fixture["entrypoints"]["public"]["routes"])
    if public != policy["publicHosts"]:
        fail("nession-public-hosts", sorted(set(public) ^ set(policy["publicHosts"])))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    disabled = sorted(site["fqdn"] for site in registry["sites"]
                      if site.get("visibility") == "public" and not site.get("enabled"))
    if disabled != policy["disabledPublicHosts"]:
        fail("nession-disabled-hosts", sorted(set(disabled) ^ set(policy["disabledPublicHosts"])))
    git_dir = root / ".git"
    if git_dir.exists():
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        if head != policy["source"]["revision"]:
            fail("nession-revision", "checked out " + head)
    return True


def expected_server_names(policy, mode):
    if mode == "canary":
        return [policy["canary"]["host"]]
    return list(policy["privateHosts"])


def expected_host_header(policy, mode):
    if mode == "canary":
        return policy["canary"]["targetHost"]
    return "$host"


def render_site_conf(policy, mode=None):
    mode = mode or policy["mode"]
    if mode not in ("canary", "full"):
        fail("mode", mode)
    names = " ".join(expected_server_names(policy, mode))
    host_header = expected_host_header(policy, mode)
    upstream = "http://{}:{}".format(policy["entrypoint"]["upstream"]["service"],
                                     policy["entrypoint"]["upstream"]["port"])
    streaming = policy["streaming"]
    lines = [
        "# Nession private entrypoint (" + mode + " mode).",
        "# Generated by scripts/slb/gateway_contract.py from",
        "# components/slb/nession-http/policy.json (nitops#17); do not edit by hand.",
        "map $http_upgrade $nession_connection_upgrade {",
        "    default upgrade;",
        "    ''      '';",
        "}",
        "",
        "server {",
        "    listen 80;",
        "    server_name " + names + ";",
        "",
        "    return 308 https://$host$request_uri;",
        "}",
        "",
        "server {",
        "    listen 443 ssl;",
        "    server_name " + names + ";",
        "",
        "    ssl_certificate     /etc/nginx/certs-active/current/tls.crt;",
        "    ssl_certificate_key /etc/nginx/certs-active/current/tls.key;",
        "    ssl_protocols       TLSv1.2 TLSv1.3;",
        "    ssl_ciphers         HIGH:!aNULL:!MD5;",
        "",
        "    location / {",
        "        if ($ssl_server_name != $host) { return 444; }",
        "        proxy_pass " + upstream + ";",
        "        proxy_http_version " + streaming["proxyHttpVersion"] + ";",
        "        proxy_set_header Host " + host_header + ";",
        "        proxy_set_header X-Real-IP $remote_addr;",
        "        proxy_set_header X-Forwarded-For $remote_addr;",
        "        proxy_set_header X-Forwarded-Proto https;",
        "        proxy_set_header X-Forwarded-Host " + host_header + ";",
        "        proxy_set_header X-Forwarded-Port 443;",
        '        proxy_set_header Forwarded "";',
        "        proxy_set_header Upgrade $http_upgrade;",
        "        proxy_set_header Connection $nession_connection_upgrade;",
        "        proxy_read_timeout " + str(streaming["proxyReadTimeoutSeconds"]) + "s;",
        "        proxy_send_timeout " + str(streaming["proxySendTimeoutSeconds"]) + "s;",
        "        proxy_buffering off;",
        "        proxy_cache off;",
        "        proxy_socket_keepalive on;",
        "    }",
        "}",
        "",
    ]
    return "\n".join(lines)


def render_configmap(policy=None, mode=None):
    policy = policy or load_policy()
    conf = render_site_conf(policy, mode)
    indented = "\n".join(("    " + line) if line else "" for line in conf.splitlines())
    return (
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: " + CONFIGMAP_NAME + "\n"
        "  namespace: " + CONFIGMAP_NAMESPACE + "\n"
        "  labels:\n"
        "    app: nginx-proxy\n"
        "data:\n"
        "  " + CONFIGMAP_KEY + ": |\n" + indented + "\n"
    )


def validate_rendered(conf, policy, mode=None):
    mode = mode or policy["mode"]
    expected_names = set(expected_server_names(policy, mode))
    host_header = expected_host_header(policy, mode)
    upstream = "http://{}:{};".format(policy["entrypoint"]["upstream"]["service"],
                                      policy["entrypoint"]["upstream"]["port"])

    if len(re.findall(r"^server \{", conf, re.M)) != 2:
        fail("rendered-server-count", "exactly the :80 redirect and :443 proxy blocks")
    for host in policy["publicHosts"] + policy["disabledPublicHosts"]:
        if host in conf:
            fail("public-host-on-private-entrypoint", host)
    if conf.count("listen 80;") != 1 or conf.count("listen 443 ssl;") != 1:
        fail("rendered-listeners")
    server_names = re.findall(r"^\s*server_name (.+);$", conf, re.M)
    if len(server_names) != 2:
        fail("rendered-server-name-count")
    rendered_names = set(server_names[0].split())
    if any("*" in name for name in rendered_names):
        fail("wildcard-authorization", sorted(rendered_names))
    if server_names[0] != server_names[1] or rendered_names != expected_names:
        fail("rendered-server-names")

    if conf.count("return 308 https://$host$request_uri;") != 1:
        fail("edge-redirect", "the :80 block must redirect exactly once")
    if conf.count("if ($ssl_server_name != $host) { return 444; }") != 1:
        fail("host-sni-consistency", "TLS Host/SNI mismatches must be rejected")
    if "proxy_pass https://" in conf or "proxy_ssl_" in conf:
        fail("higress-tls-dependency", "migrated private hosts must not use a TLS hop")
    if "$proxy_add_x_forwarded_for" in conf:
        fail("forwarded-header-append", "client XFF must be replaced, not appended")
    if conf.count("proxy_pass " + upstream) != 1:
        fail("rendered-upstream", upstream)
    if conf.count("ssl_certificate     /etc/nginx/certs-active/current/tls.crt;") != 1 or \
            conf.count("ssl_certificate_key /etc/nginx/certs-active/current/tls.key;") != 1:
        fail("certificate-reference", "the SLB must terminate with the managed wildcard")

    required = [
        "proxy_http_version " + policy["streaming"]["proxyHttpVersion"] + ";",
        "proxy_set_header Host " + host_header + ";",
        "proxy_set_header X-Real-IP $remote_addr;",
        "proxy_set_header X-Forwarded-For $remote_addr;",
        "proxy_set_header X-Forwarded-Proto https;",
        "proxy_set_header X-Forwarded-Host " + host_header + ";",
        "proxy_set_header X-Forwarded-Port 443;",
        'proxy_set_header Forwarded "";',
        "proxy_set_header Upgrade $http_upgrade;",
        "proxy_set_header Connection $nession_connection_upgrade;",
        "proxy_read_timeout " + str(policy["streaming"]["proxyReadTimeoutSeconds"]) + "s;",
        "proxy_send_timeout " + str(policy["streaming"]["proxySendTimeoutSeconds"]) + "s;",
        "proxy_buffering off;",
        "proxy_cache off;",
        "proxy_socket_keepalive on;",
    ]
    for marker in required:
        if marker not in conf:
            fail("rendered-marker-missing", marker)
    return True


def check_configmap(text, policy, mode=None):
    mode = mode or policy["mode"]
    document = yaml.safe_load(text)
    if not isinstance(document, dict) or document.get("kind") != "ConfigMap":
        fail("configmap-kind")
    metadata = document.get("metadata") or {}
    if metadata.get("name") != CONFIGMAP_NAME or metadata.get("namespace") != CONFIGMAP_NAMESPACE:
        fail("configmap-identity")
    data = document.get("data") or {}
    if sorted(data) != [CONFIGMAP_KEY]:
        fail("configmap-keys", sorted(data))
    expected = render_site_conf(policy, mode)
    if data[CONFIGMAP_KEY] != expected:
        fail("configmap-drift", "regenerate with scripts/slb/gateway_contract.py render")
    validate_rendered(data[CONFIGMAP_KEY], policy, mode)
    return data[CONFIGMAP_KEY]


def fingerprint(policy, mode=None):
    return sha256_text(render_site_conf(policy, mode))


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["render", "check", "verify-nession"])
    parser.add_argument("--mode", choices=["canary", "full"])
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    parser.add_argument("--configmap", type=Path, default=CONFIGMAP_PATH)
    parser.add_argument("--nession-dir", type=Path)
    args = parser.parse_args(argv)

    policy = load_policy(args.policy)
    if args.command == "render":
        mode = args.mode or policy["mode"]
        validate_policy(policy)
        sys.stdout.write(render_configmap(policy, mode))
        return 0
    if args.command == "check":
        validate_policy(policy, args.nession_dir)
        mode = args.mode or policy["mode"]
        conf = check_configmap(args.configmap.read_text(encoding="utf-8"), policy, mode)
        print("NITOPS_SLB_TRUST_POLICY_V1 mode={} hosts={} fingerprint={}".format(
            mode, len(expected_server_names(policy, mode)), sha256_text(conf)))
        return 0
    if args.command == "verify-nession":
        if not args.nession_dir:
            parser.error("verify-nession requires --nession-dir")
        validate_policy(policy)
        check_nession_source(policy, args.nession_dir)
        print("NESSION_POLICY_MATCH revision={} hosts={}".format(
            policy["source"]["revision"], len(policy["privateHosts"])))
        return 0
    parser.error("unknown command")


if __name__ == "__main__":
    try:
        sys.exit(cli(sys.argv[1:]))
    except PolicyError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
