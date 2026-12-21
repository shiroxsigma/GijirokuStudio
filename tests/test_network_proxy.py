"""Unit tests for application-scoped proxy and custom CA settings."""
import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from gijiroku.network import (
    DEFAULT_NO_PROXY,
    NetworkConfigError,
    apply_network_settings,
    default_network_settings,
    hide_secrets,
    normalize_network_settings,
    open_http_connection,
    protect_secret,
    resolve_proxy_for_url,
    serialize_network_settings,
    test_network_connectivity,
    unprotect_secret,
    validate_network_settings,
)


class NetworkValidationTests(unittest.TestCase):
    def test_manual_url_and_credential_validation(self):
        cfg = validate_network_settings({
            "mode": "manual",
            "url": "http://proxy.example.com:8080/",
            "username": "alice",
            "password": "secret!",
            "no_proxy": "corp.local, .internal.example",
        })
        self.assertEqual(cfg["url"], "http://proxy.example.com:8080")
        self.assertEqual(cfg["username"], "alice")

        for bad in (
            {"mode": "invalid"},
            {"mode": "manual", "url": ""},
            {"mode": "manual", "url": "http://user:pass@proxy.example.com:8080"},
            {"mode": "manual", "url": "http://proxy.example.com:8080/path"},
            {"mode": "manual", "url": "socks5://proxy.example.com:1080"},
            {"mode": "manual", "url": "http://proxy.example.com:8080", "password": "only-password"},
            {"mode": "inherit", "no_proxy": "a.local\nb.local"},
            {"mode": "inherit", "ca_file": "Z:/nonexistent_ca_bundle_12345.pem"},
        ):
            with self.subTest(bad=bad), self.assertRaises(NetworkConfigError):
                validate_network_settings(bad)

    def test_ca_file_must_exist_and_resolves_to_abs_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            pem = Path(tmp) / "corp-ca.pem"
            pem.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n", encoding="utf-8")
            cfg = validate_network_settings({"mode": "inherit", "ca_file": str(pem)})
            self.assertEqual(cfg["ca_file"], os.path.abspath(str(pem)))


class CredentialProtectionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows DPAPI test")
    def test_dpapi_roundtrip_and_serialize_respects_remember_flag(self):
        protected = protect_secret("p@ss:w0rd/日本語")
        self.assertTrue(protected.startswith("dpapi:"))
        self.assertNotIn("p@ss", protected)
        self.assertEqual(unprotect_secret(protected), "p@ss:w0rd/日本語")

        raw = {
            "mode": "manual",
            "url": "http://proxy.example.com:8080",
            "username": "alice",
            "password": "top-secret-password",
            "remember_credentials": False,
        }
        not_saved = serialize_network_settings(raw)
        self.assertEqual(not_saved["username"], "")
        self.assertEqual(not_saved["password_protected"], "")

        raw["remember_credentials"] = True
        saved = serialize_network_settings(raw)
        self.assertEqual(saved["username"], "alice")
        self.assertTrue(saved["password_protected"].startswith("dpapi:"))
        self.assertNotIn("top-secret-password", saved["password_protected"])

        loaded = normalize_network_settings(saved)
        self.assertEqual(loaded["username"], "alice")
        self.assertEqual(loaded["password"], "top-secret-password")


class NetworkApplyAndRoutingTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: apply_network_settings(default_network_settings()))

    def test_apply_manual_and_direct_updates_env_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            pem = Path(tmp) / "corp.pem"
            pem.write_text("dummy", encoding="utf-8")
            with patch("gijiroku.network._ssl_context", return_value=None):
                apply_network_settings({
                    "mode": "manual",
                    "url": "http://proxy.corp.local:3128",
                    "username": "alice",
                    "password": "s3cr3t@pw",
                    "no_proxy": "corp.local",
                    "ca_file": str(pem),
                })

            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://alice:s3cr3t%40pw@proxy.corp.local:3128")
            self.assertEqual(os.environ.get("HTTP_PROXY"), "http://alice:s3cr3t%40pw@proxy.corp.local:3128")
            self.assertIn("127.0.0.1", os.environ.get("NO_PROXY", ""))
            self.assertIn("corp.local", os.environ.get("NO_PROXY", ""))
            self.assertEqual(os.environ.get("SSL_CERT_FILE"), os.path.abspath(str(pem)))
            self.assertEqual(os.environ.get("PIP_CERT"), os.path.abspath(str(pem)))

            redacted = hide_secrets("failed via http://alice:s3cr3t%40pw@proxy.corp.local:3128 (s3cr3t@pw)")
            self.assertNotIn("s3cr3t", redacted)
            self.assertIn("http://***@proxy.corp.local:3128", redacted)

            apply_network_settings({"mode": "direct"})
            self.assertNotIn("HTTPS_PROXY", os.environ)
            self.assertNotIn("HTTP_PROXY", os.environ)
            self.assertEqual(os.environ.get("NO_PROXY"), "*")

    def test_loopback_and_no_proxy_always_bypass_manual_proxy(self):
        cfg = {
            "mode": "manual",
            "url": "http://proxy.corp.local:8080",
            "username": "bob",
            "password": "pw",
            "no_proxy": "intranet.local, .internal.example",
        }
        self.assertEqual(resolve_proxy_for_url("http://127.0.0.1:8443/api/v1/recordings/1", cfg), "")
        self.assertEqual(resolve_proxy_for_url("http://localhost:11434/api/chat", cfg), "")
        self.assertEqual(resolve_proxy_for_url("https://intranet.local/api", cfg), "")
        self.assertEqual(resolve_proxy_for_url("https://api.internal.example/v1", cfg), "")
        self.assertEqual(
            resolve_proxy_for_url("https://notes.example.com:8443/api", cfg),
            "http://bob:pw@proxy.corp.local:8080",
        )

    def test_open_http_connection_sets_https_tunnel_with_proxy_auth(self):
        cfg = {
            "mode": "manual",
            "url": "http://proxy.corp.local:8080",
            "username": "bob",
            "password": "pw",
            "no_proxy": DEFAULT_NO_PROXY,
        }
        fake_conn = MagicMock()
        with patch("gijiroku.network.http.client.HTTPSConnection", return_value=fake_conn) as https_cls:
            conn, prefix, headers = open_http_connection("https://notes.example.com:8443", timeout=45, cfg=cfg)
        self.assertIs(conn, fake_conn)
        self.assertEqual(prefix, "")
        self.assertEqual(headers, {})
        self.assertEqual(https_cls.call_args.args, ("proxy.corp.local", 8080))
        expected_auth = "Basic " + base64.b64encode(b"bob:pw").decode("ascii")
        fake_conn.set_tunnel.assert_called_once_with(
            "notes.example.com", 8443, headers={"Proxy-Authorization": expected_auth}
        )

    def test_connectivity_probe_reports_ok_and_masks_error_secrets(self):
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = MagicMock(status=200)
        fake_opener = MagicMock()
        fake_opener.open.side_effect = [
            fake_resp,
            RuntimeError("proxy failed http://alice:secret123@proxy:8080"),
        ]
        with patch("gijiroku.network.build_urllib_opener", return_value=fake_opener):
            results = test_network_connectivity(
                {"mode": "manual", "url": "http://proxy:8080", "username": "alice", "password": "secret123"},
                targets=(("A", "https://a.example/"), ("B", "https://b.example/")),
            )
        self.assertEqual(results[0][:3], ("A", "https://a.example/", True))
        self.assertEqual(results[1][:3], ("B", "https://b.example/", False))
        self.assertNotIn("secret123", results[1][3])


if __name__ == "__main__":
    unittest.main()
