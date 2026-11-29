import copy
import json
import os
import unittest

import yaml

import gateway_contract as contract


def policy_copy():
    return copy.deepcopy(contract.load_policy())


class PolicyValidationTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy_copy()

    def assert_rejected(self, policy, invariant, detail=None):
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_policy(policy)
        self.assertIn(invariant, str(caught.exception))
        if detail:
            self.assertIn(detail, str(caught.exception))

    def test_reviewed_fixture_is_valid(self):
        self.assertTrue(contract.validate_policy(self.policy))
        self.assertEqual(self.policy["mode"], "full")
        self.assertEqual(len(self.policy["privateHosts"]), 23)
        self.assertEqual(self.policy["publicHosts"],
                         ["staging-mcp-nession.bestnathan.top"])
        self.assertEqual(self.policy["disabledPublicHosts"],
                         ["mcp-nession.bestnathan.top"])

    def test_short_or_missing_revision_is_rejected(self):
        self.policy["source"]["revision"] = "378794d"
        self.assert_rejected(self.policy, "source-revision")
        self.policy["source"]["revision"] = None
        self.assert_rejected(self.policy, "source-revision")

    def test_wildcard_host_is_rejected(self):
        self.policy["privateHosts"][0] = "*.bestnathan.top"
        self.assert_rejected(self.policy, "wildcard-authorization")

    def test_public_host_on_private_entrypoint_is_rejected(self):
        self.policy["privateHosts"].append("staging-mcp-nession.bestnathan.top")
        self.policy["privateHosts"].sort()
        self.policy["hostCount"] = len(self.policy["privateHosts"])
        self.assert_rejected(self.policy, "public-host-on-private-entrypoint")

    def test_disabled_public_host_on_private_entrypoint_is_rejected(self):
        self.policy["privateHosts"].append("mcp-nession.bestnathan.top")
        self.policy["privateHosts"].sort()
        self.policy["hostCount"] = len(self.policy["privateHosts"])
        self.assert_rejected(self.policy, "public-host-on-private-entrypoint")

    def test_canary_target_must_be_private(self):
        self.policy["canary"]["targetHost"] = "staging-mcp-nession.bestnathan.top"
        self.assert_rejected(self.policy, "canary-target")

    def test_canary_must_not_be_published(self):
        self.policy["canary"]["publishedDns"] = True
        self.assert_rejected(self.policy, "canary-dns")

    def test_https_upstream_is_rejected(self):
        self.policy["entrypoint"]["upstream"]["protocol"] = "https"
        self.policy["entrypoint"]["upstream"]["port"] = 443
        self.policy["entrypoint"]["upstream"]["tls"] = True
        self.assert_rejected(self.policy, "higress-tls-dependency")

    def test_header_append_contract_is_rejected(self):
        self.policy["headers"]["xForwardedFor"] = "append"
        self.assert_rejected(self.policy, "header-contract")

    def test_heartbeat_must_fit_inside_higress_idle_timeout(self):
        self.policy["streaming"]["requiredHeartbeatMaxSeconds"] = 180
        self.assert_rejected(self.policy, "streaming-contract")

    def test_literal_address_is_rejected(self):
        self.policy["note"] = "source 192.168.2.86"
        self.assert_rejected(self.policy, "literal-address")

    def test_literal_url_is_rejected(self):
        self.policy["note"] = "https://example.invalid/policy.json"
        self.assert_rejected(self.policy, "literal-url")

    def test_invalid_mode_is_rejected(self):
        self.policy["mode"] = "shadow"
        self.assert_rejected(self.policy, "mode")

    def test_host_count_drift_is_rejected(self):
        self.policy["hostCount"] = 22
        self.assert_rejected(self.policy, "host-count")


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy_copy()

    def test_checked_in_full_configmap_matches_render(self):
        text = contract.CONFIGMAP_PATH.read_text(encoding="utf-8")
        conf = contract.check_configmap(text, self.policy)
        self.assertIn("server_name " + " ".join(self.policy["privateHosts"]) + ";", conf)
        self.assertIn("proxy_set_header Host $host;", conf)

    def test_canary_mode_remains_renderable_for_rollback(self):
        text = contract.render_configmap(self.policy, "canary")
        conf = contract.check_configmap(text, self.policy, "canary")
        self.assertIn("server_name staging-canary-nession.bestnathan.top;", conf)
        self.assertIn("proxy_set_header Host staging-nession.bestnathan.top;", conf)

    def test_render_is_deterministic(self):
        first = contract.render_configmap(self.policy, "canary")
        second = contract.render_configmap(policy_copy(), "canary")
        self.assertEqual(first, second)
        self.assertEqual(contract.fingerprint(self.policy, "canary"),
                         contract.fingerprint(policy_copy(), "canary"))

    def test_full_mode_serves_exactly_the_reviewed_private_hosts(self):
        conf = contract.render_site_conf(self.policy, "full")
        contract.validate_rendered(conf, self.policy, "full")
        names = set()
        for line in conf.splitlines():
            if line.strip().startswith("server_name "):
                names.update(line.strip()[len("server_name "):-1].split())
        self.assertEqual(names, set(self.policy["privateHosts"]))
        self.assertNotIn("staging-mcp-nession.bestnathan.top", conf)
        self.assertNotIn("mcp-nession.bestnathan.top", conf)
        self.assertNotIn("*", conf.split("server_name ", 1)[1].split(";", 1)[0])

    def test_full_mode_configmap_passes_the_drift_check(self):
        text = contract.render_configmap(self.policy, "full")
        contract.check_configmap(text, self.policy, "full")

    def test_rendered_https_upstream_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;",
            "proxy_pass https://higress-gateway.higress-system.svc.cluster.local:443;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("higress-tls-dependency", str(caught.exception))

    def test_rendered_xff_append_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "proxy_set_header X-Forwarded-For $remote_addr;",
            "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("forwarded-header-append", str(caught.exception))

    def test_rendered_missing_xfp_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "        proxy_set_header X-Forwarded-Proto https;\n", "")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("rendered-marker-missing", str(caught.exception))

    def test_rendered_missing_forwarded_drop_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            '        proxy_set_header Forwarded "";\n', "")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("rendered-marker-missing", str(caught.exception))

    def test_rendered_buffering_or_timeout_removal_is_rejected(self):
        base = contract.render_site_conf(self.policy, "canary")
        for marker, invariant in [
            ("        proxy_buffering off;\n", "rendered-marker-missing"),
            ("        proxy_read_timeout 3600s;\n", "rendered-marker-missing"),
            ("        proxy_cache off;\n", "rendered-marker-missing"),
            ("        proxy_socket_keepalive on;\n", "rendered-marker-missing"),
        ]:
            with self.subTest(marker=marker):
                conf = base.replace(marker, "")
                with self.assertRaises(contract.PolicyError) as caught:
                    contract.validate_rendered(conf, self.policy, "canary")
                self.assertIn(invariant, str(caught.exception))

    def test_rendered_wildcard_server_name_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "server_name staging-canary-nession.bestnathan.top;",
            "server_name *.bestnathan.top;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("wildcard-authorization", str(caught.exception))

    def test_rendered_public_host_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "server_name staging-canary-nession.bestnathan.top;",
            "server_name staging-mcp-nession.bestnathan.top;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("public-host-on-private-entrypoint", str(caught.exception))

    def test_rendered_proxy_ssl_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "        proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;",
            "        proxy_pass http://higress-gateway.higress-system.svc.cluster.local:80;\n"
            "        proxy_ssl_verify off;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("higress-tls-dependency", str(caught.exception))

    def test_rendered_non_308_redirect_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "return 308 https://$host$request_uri;",
            "return 301 https://$host$request_uri;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("edge-redirect", str(caught.exception))

    def test_rendered_missing_host_sni_check_is_rejected(self):
        conf = contract.render_site_conf(self.policy, "canary").replace(
            "        if ($ssl_server_name != $host) { return 444; }\n", "")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.validate_rendered(conf, self.policy, "canary")
        self.assertIn("host-sni-consistency", str(caught.exception))

    def test_configmap_drift_is_rejected(self):
        text = contract.render_configmap(self.policy, "canary").replace(
            "proxy_set_header X-Forwarded-Proto https;",
            "proxy_set_header X-Forwarded-Proto http;")
        with self.assertRaises(contract.PolicyError) as caught:
            contract.check_configmap(text, self.policy, "canary")
        self.assertIn("configmap-drift", str(caught.exception))


class CrossRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy_copy()

    def test_reviewed_nession_checkout_matches_when_available(self):
        nession_dir = os.environ.get("NESSION_DIR")
        if not nession_dir:
            self.skipTest("set NESSION_DIR to a reviewed BestNathan/nession checkout")
        self.assertTrue(contract.check_nession_source(self.policy, nession_dir))

    def test_mismatched_nession_policy_sha_is_rejected(self):
        nession_dir = os.environ.get("NESSION_DIR")
        if not nession_dir:
            self.skipTest("set NESSION_DIR to a reviewed BestNathan/nession checkout")
        policy = policy_copy()
        policy["source"]["policySha256"] = "0" * 64
        with self.assertRaises(contract.PolicyError) as caught:
            contract.check_nession_source(policy, nession_dir)
        self.assertIn("nession-policy-sha", str(caught.exception))



class HigressUpstreamTests(unittest.TestCase):
    def setUp(self):
        self.service = yaml.safe_load(
            (contract.ROOT / "components/higress/service-gateway.yaml").read_text())
        self.deployment = yaml.safe_load(
            (contract.ROOT / "components/higress/deployment-gateway.yaml").read_text())

    def test_private_http_nodeport_is_the_stable_upstream(self):
        self.assertEqual(self.service["metadata"]["name"], "higress-gateway")
        self.assertEqual(self.service["metadata"]["namespace"], "higress-system")
        self.assertEqual(self.service["spec"]["type"], "NodePort")
        ports = {port["name"]: port for port in self.service["spec"]["ports"]}
        self.assertEqual(ports["http"]["port"], 80)
        self.assertEqual(ports["http"]["targetPort"], 80)
        self.assertEqual(ports["http"]["nodePort"], 31693)
        self.assertEqual(ports["https"]["port"], 443)
        self.assertEqual(ports["https"]["nodePort"], 32077)
        self.assertIn(self.service["spec"].get("externalTrafficPolicy", "Cluster"),
                      ("Cluster", "Local"))
        self.assertEqual(self.deployment["spec"]["replicas"], 2)
        service_name = self.service["metadata"]["name"] + "." + \
            self.service["metadata"]["namespace"] + ".svc.cluster.local"
        self.assertEqual(
            contract.load_policy()["entrypoint"]["upstream"]["service"], service_name)


if __name__ == "__main__":
    unittest.main()
