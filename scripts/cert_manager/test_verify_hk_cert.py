import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import verify_hk_cert

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/cert_manager/verify_hk_cert.py"
HOST = "staging-mcp-nession.bestnathan.top"


def openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True, text=True)


class PKI:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.ca = self.root / "ca.pem"
        self.int_key = self.root / "int.key"
        self.int_pem = self.root / "int.pem"
        openssl("req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes", "-days", "365",
                "-subj", "/CN=nitops-test-root", "-keyout", str(self.root / "ca.key"),
                "-out", str(self.ca),
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=nitops-test-int",
                "-keyout", str(self.int_key), "-out", str(self.root / "int.csr"))
        ext = self.root / "int.ext"
        ext.write_text("basicConstraints=critical,CA:TRUE\n"
                       "keyUsage=critical,keyCertSign,cRLSign\n")
        openssl("x509", "-req", "-in", str(self.root / "int.csr"), "-CA", str(self.ca),
                "-CAkey", str(self.root / "ca.key"), "-CAcreateserial", "-days", "365",
                "-sha256", "-extfile", str(ext), "-out", str(self.int_pem))

    def leaf(self, name, *sans, days=90, key=None, ca=None, ca_key=None):
        key = Path(key) if key else self.root / (name + ".key")
        csr = self.root / (name + ".csr")
        cert = self.root / (name + ".pem")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + sans[0],
                "-keyout", str(key), "-out", str(csr))
        ext = self.root / (name + ".ext")
        ext.write_text("subjectAltName=" + ",".join("DNS:" + san for san in sans) + "\n"
                       "basicConstraints=CA:FALSE\n"
                       "keyUsage=digitalSignature,keyEncipherment\n"
                       "extendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", str(csr),
                "-CA", str(ca or self.int_pem), "-CAkey", str(ca_key or self.int_key),
                "-CAcreateserial", "-days", str(days), "-sha256",
                "-extfile", str(ext), "-out", str(cert))
        chain = self.root / (name + ".chain")
        chain.write_bytes(cert.read_bytes() + (Path(ca or self.int_pem).read_bytes()))
        return chain, key


class HkCertificateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="hk-cert-test-")
        cls.pki = PKI(cls.tmp.name)
        cls.valid_chain, cls.valid_key = cls.pki.leaf("hk", HOST)
        cls.slb_chain, _ = cls.pki.leaf("slb", "*.bestnathan.top")
        cls.wildcard_chain, cls.wildcard_key = cls.pki.leaf("wildcard", "*.bestnathan.top")
        cls.extra_chain, cls.extra_key = cls.pki.leaf(
            "extra", HOST, "other.bestnathan.top")
        cls.wrong_host_chain, cls.wrong_host_key = cls.pki.leaf(
            "wrong", "other.bestnathan.top")
        cls.short_chain, cls.short_key = cls.pki.leaf("short", HOST, days=1)
        cls.other_key_chain, cls.other_key = cls.pki.leaf("otherkey", HOST)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def verify(self, chain, key, **kwargs):
        return verify_hk_cert.check_certificate(
            chain, key, self.pki.ca, HOST, kwargs.pop("min_validity_days", 30), **kwargs)

    def assert_rejected(self, chain, key, message, **kwargs):
        with self.assertRaises(verify_hk_cert.VerifyError) as caught:
            self.verify(chain, key, **kwargs)
        self.assertIn(message, str(caught.exception))

    def test_valid_delivery_matches_the_receipt_shape(self):
        result = self.verify(self.valid_chain, self.valid_key,
                             slb_cert=self.slb_chain, workflow="hk-delivery",
                             run_id="12345")
        self.assertEqual(result["owner"], "nitops")
        self.assertEqual(result["san"], [HOST])
        self.assertTrue(result["serial"])
        self.assertTrue(result["notAfter"])
        self.assertTrue(result["chainVerified"])
        self.assertTrue(result["publiclyTrusted"])
        self.assertTrue(result["keyDistinctFromSlb"])
        self.assertEqual(result["readback"], {"workflow": "hk-delivery", "runId": 12345})

    def test_wildcard_san_is_rejected(self):
        self.assert_rejected(self.wildcard_chain, self.wildcard_key, "narrowly scoped")

    def test_extra_san_is_rejected(self):
        self.assert_rejected(self.extra_chain, self.extra_key, "exactly one DNS SAN")

    def test_wrong_host_is_rejected(self):
        self.assert_rejected(self.wrong_host_chain, self.wrong_host_key, "narrowly scoped")

    def test_mismatched_key_is_rejected(self):
        self.assert_rejected(self.valid_chain, self.other_key, "do not match")

    def test_expiring_certificate_is_rejected(self):
        self.assert_rejected(self.short_chain, self.short_key, "renewal window")

    def test_shared_slb_key_is_rejected(self):
        self.assert_rejected(self.valid_chain, self.valid_key, "distinct from the SLB",
                             slb_cert=self.valid_chain)

    def test_untrusted_chain_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="hk-cert-untrusted-") as other_dir:
            other = PKI(other_dir)
            chain, key = other.leaf("untrusted", HOST)
            self.assert_rejected(chain, key, "not trusted by the CA bundle",
                                 slb_cert=self.slb_chain)

    def test_cli_emits_sanitized_json_without_key_material(self):
        process = subprocess.run(
            [sys.executable, str(SCRIPT),
             "--cert", str(self.valid_chain), "--key", str(self.valid_key),
             "--ca-bundle", str(self.pki.ca), "--slb-cert", str(self.slb_chain),
             "--workflow", "hk-delivery", "--run-id", "12345"],
            capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("PRIVATE KEY", process.stdout)
        payload = json.loads(process.stdout)
        self.assertEqual(payload["san"], [HOST])
        self.assertTrue(payload["keyDistinctFromSlb"])


if __name__ == "__main__":
    unittest.main()
