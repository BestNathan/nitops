#!/usr/bin/env python3
"""Verify a delivered HK public certificate without exposing key material.

nitops owns issuance and the Secret; the HK consumer owns installation. This
tool is the delivery gate the HK side (or an authorized operator) runs after
fetching Secret hk-gateway-tls/hk-nession-public-tls over VPN. It emits the
sanitized tls.hk.readback block consumed by the cross-repository cutover
receipt (nession scripts/ci/site-registry/gateway-rollout.mjs).
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CERT_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n?", re.S)
DEFAULT_HOST = "staging-mcp-nession.bestnathan.top"


class VerifyError(Exception):
    pass


def run(args, input_text=None):
    try:
        return subprocess.run(
            args, input=input_text, text=True, capture_output=True,
            check=True, timeout=20).stdout
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip().splitlines()
        raise VerifyError((detail[-1] if detail else "command failed") +
                          " [" + " ".join(args[:3]) + "]")


def split_chain(cert_path):
    data = Path(cert_path).read_bytes()
    blocks = CERT_BLOCK.findall(data)
    if len(blocks) < 2:
        raise VerifyError("tls.crt must contain the leaf and its intermediates")
    return blocks


def clean_pem(blocks):
    return b"".join(block if block.endswith(b"\n") else block + b"\n" for block in blocks)


def certificate_san(leaf):
    output = run(["openssl", "x509", "-in", str(leaf), "-noout", "-ext", "subjectAltName"])
    names = re.findall(r"DNS:([^,\s]+)", output)
    if not names:
        raise VerifyError("certificate has no DNS subjectAltName")
    return names


def certificate_field(leaf, option):
    output = run(["openssl", "x509", "-in", str(leaf), "-noout", option]).strip()
    return output.split("=", 1)[1] if "=" in output else output


def verify_chain(leaf, intermediates, ca_bundle):
    try:
        run(["openssl", "verify", "-CAfile", str(ca_bundle),
             "-untrusted", str(intermediates), str(leaf)])
    except VerifyError:
        raise VerifyError("certificate chain is not trusted by the CA bundle")


def public_key(pem_path):
    return run(["openssl", "x509", "-in", str(pem_path), "-noout", "-pubkey"]).strip()


def private_key_public(key_path):
    return run(["openssl", "pkey", "-in", str(key_path), "-pubout"]).strip()


def check_certificate(cert_path, key_path, ca_bundle, expected_host,
                      min_validity_days, slb_cert=None, workflow=None, run_id=None):
    blocks = split_chain(cert_path)
    with tempfile.TemporaryDirectory(prefix="hk-cert-") as tmp:
        tmp_path = Path(tmp)
        leaf = tmp_path / "leaf.pem"
        intermediates = tmp_path / "intermediates.pem"
        leaf.write_bytes(clean_pem(blocks[:1]))
        intermediates.write_bytes(clean_pem(blocks[1:]))

        names = certificate_san(leaf)
        if len(names) != 1:
            raise VerifyError("HK certificate must contain exactly one DNS SAN, got " +
                              ", ".join(names))
        if names[0] != expected_host or "*" in names[0]:
            raise VerifyError("HK certificate SAN is not the narrowly scoped host: " +
                              names[0])

        verify_chain(leaf, intermediates, ca_bundle)
        if public_key(leaf) != private_key_public(key_path):
            raise VerifyError("certificate and private key do not match")
        try:
            run(["openssl", "x509", "-in", str(leaf), "-noout", "-checkend",
                 str(min_validity_days * 86400)])
        except VerifyError:
            raise VerifyError("certificate expires inside the renewal window")

        serial = certificate_field(leaf, "-serial").upper()
        if not re.fullmatch(r"[0-9A-F]+", serial):
            raise VerifyError("certificate serial is not a positive hex value")
        not_after = certificate_field(leaf, "-enddate")
        key_distinct = None
        if slb_cert:
            if public_key(Path(slb_cert)) == public_key(leaf):
                raise VerifyError("HK certificate key must be distinct from the SLB wildcard")
            key_distinct = True

    result = {
        "owner": "nitops",
        "san": names,
        "serial": serial,
        "notAfter": not_after,
        "chainVerified": True,
        "publiclyTrusted": True,
        "keyDistinctFromSlb": key_distinct,
    }
    if workflow or run_id:
        result["readback"] = {}
        if workflow:
            result["readback"]["workflow"] = workflow
        if run_id:
            result["readback"]["runId"] = int(run_id)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cert", required=True, type=Path,
                        help="delivered fullchain PEM (leaf first)")
    parser.add_argument("--key", required=True, type=Path,
                        help="delivered private key PEM")
    parser.add_argument("--ca-bundle", type=Path, default=Path("/etc/ssl/certs/ca-certificates.crt"))
    parser.add_argument("--expected-host", default=DEFAULT_HOST)
    parser.add_argument("--min-validity-days", type=int, default=30)
    parser.add_argument("--slb-cert", type=Path,
                        help="SLB wildcard certificate; when set, keys must differ")
    parser.add_argument("--workflow", help="authenticated readback workflow name")
    parser.add_argument("--run-id", help="authenticated readback Run ID")
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.workflow) != bool(args.run_id):
        parser.error("--workflow and --run-id must be provided together")

    try:
        result = check_certificate(
            args.cert, args.key, args.ca_bundle, args.expected_host,
            args.min_validity_days, args.slb_cert, args.workflow, args.run_id)
    except VerifyError as error:
        print("HK certificate verification failed: " + str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2 if args.pretty else None, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
