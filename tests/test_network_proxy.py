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
    _ProxyAuthHTTPSConnection,
    _WindowsSSPIClient,
    _parse_proxy_authenticate,
    _pick_proxy_auth_scheme,
    _split_ntlm_username,
    apply_network_settings,
    build_urllib_opener,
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
        cfg_basic = {
            "mode": "manual",
            "auth_type": "basic",
            "url": "http://proxy.corp.local:8080",
            "username": "bob",
            "password": "pw",
            "no_proxy": DEFAULT_NO_PROXY,
        }
        fake_conn = MagicMock()
        with patch("gijiroku.network.http.client.HTTPSConnection", return_value=fake_conn) as https_cls:
            conn, prefix, headers = open_http_connection("https://notes.example.com:8443", timeout=45, cfg=cfg_basic)
        self.assertIs(conn, fake_conn)
        self.assertEqual(prefix, "")
        self.assertEqual(headers, {})
        self.assertEqual(https_cls.call_args.args, ("proxy.corp.local", 8080))
        expected_auth = "Basic " + base64.b64encode(b"bob:pw").decode("ascii")
        fake_conn.set_tunnel.assert_called_once_with(
            "notes.example.com", 8443, headers={"Proxy-Authorization": expected_auth}
        )

        # In auto/ntlm mode, open_http_connection uses _ProxyAuthHTTPSConnection for 407 NTLM/Negotiate.
        cfg_ntlm = {
            "mode": "manual",
            "auth_type": "ntlm",
            "url": "http://proxy.corp.local:8080",
            "username": "CORP\\bob",
            "password": "pw",
            "no_proxy": DEFAULT_NO_PROXY,
        }
        conn2, prefix2, headers2 = open_http_connection("https://notes.example.com:8443", timeout=45, cfg=cfg_ntlm)
        self.assertIsInstance(conn2, _ProxyAuthHTTPSConnection)
        self.assertEqual(conn2._proxy_auth_type, "ntlm")
        self.assertEqual(conn2._proxy_username, "CORP\\bob")
        self.assertEqual(conn2._tunnel_host, "notes.example.com")
        self.assertEqual(conn2._tunnel_port, 8443)
        self.assertEqual(prefix2, "")
        self.assertEqual(headers2, {})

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


class _FakeSSPIClient:
    """Deterministic 2-step SSPI double for verifying 3-way proxy handshakes."""

    def __init__(self, scheme, host, username, password):
        self.scheme = scheme
        self.host = host
        self.username = username
        self.password = password
        self.seen_tokens = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def step(self, server_token=None):
        self.seen_tokens.append(server_token)
        if server_token is None:
            return b"NTLMSSP\x00TYPE1"
        if server_token == b"NTLMSSP\x00TYPE2":
            return b"NTLMSSP\x00TYPE3"
        return b""


class NtlmProxyAuthTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: apply_network_settings(default_network_settings()))

    def test_auth_type_validation_and_ntlm_hides_basic_from_env(self):
        with self.assertRaises(NetworkConfigError):
            validate_network_settings({"mode": "manual", "url": "http://p:8080", "auth_type": "digest"})

        cfg = validate_network_settings({
            "mode": "manual",
            "auth_type": "ntlm",
            "url": "http://proxy.corp.local:8080",
            "username": "CORP\\alice",
            "password": "pw",
        })
        self.assertEqual(cfg["auth_type"], "ntlm")
        self.assertEqual(_split_ntlm_username("CORP\\alice"), ("CORP", "alice"))
        self.assertEqual(_split_ntlm_username("alice@corp.local"), ("", "alice@corp.local"))

        # NTLM mode must NOT put plaintext user:pass@ into HTTP_PROXY/HTTPS_PROXY.
        with patch("gijiroku.network._ssl_context", return_value=None):
            apply_network_settings(cfg)
        self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://proxy.corp.local:8080")
        self.assertEqual(os.environ.get("HTTP_PROXY"), "http://proxy.corp.local:8080")

        saved = serialize_network_settings(cfg)
        self.assertEqual(saved["auth_type"], "ntlm")

    def test_scheme_parsing_and_selection(self):
        offered = _parse_proxy_authenticate([
            'Negotiate',
            'NTLM TlRMTVNTUAACAAAA',
            'Basic realm="corp"',
        ])
        self.assertEqual(offered["negotiate"], "")
        self.assertEqual(offered["ntlm"], "TlRMTVNTUAACAAAA")
        self.assertIn("realm", offered["basic"])

        self.assertEqual(_pick_proxy_auth_scheme(offered, "basic", True), "Basic")
        self.assertIsNone(_pick_proxy_auth_scheme(offered, "basic", False))
        self.assertEqual(_pick_proxy_auth_scheme(offered, "ntlm", False), "Negotiate")
        self.assertEqual(_pick_proxy_auth_scheme({"ntlm": ""}, "ntlm", False), "NTLM")
        self.assertIsNone(_pick_proxy_auth_scheme({"basic": 'realm="x"'}, "ntlm", True))
        self.assertEqual(_pick_proxy_auth_scheme({"basic": 'realm="x"'}, "auto", True), "Basic")

    @unittest.skipUnless(os.name == "nt", "Windows SSPI test")
    def test_real_windows_sspi_generates_ntlm_type1_token(self):
        with _WindowsSSPIClient("NTLM", "HTTP/proxy.example.com") as sso:
            tok = sso.step(None)
            self.assertTrue(tok.startswith(b"NTLMSSP\x00"))
        with _WindowsSSPIClient("NTLM", "HTTP/proxy.example.com", "CORP\\alice", "secret") as explicit:
            tok2 = explicit.step(None)
            self.assertTrue(tok2.startswith(b"NTLMSSP\x00"))

    def test_https_connect_tunnel_performs_3way_ntlm_handshake(self):
        import socket
        import threading

        seen_auth = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _proxy():
            conn, _ = srv.accept()
            with conn:
                for step in range(3):
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        data += chunk
                    text = data.decode("latin-1")
                    auth_line = next(
                        (ln.split(":", 1)[1].strip() for ln in text.splitlines()
                         if ln.lower().startswith("proxy-authorization:")),
                        "",
                    )
                    seen_auth.append(auth_line)
                    if step == 0:
                        conn.sendall(
                            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            b"Proxy-Authenticate: NTLM\r\n"
                            b"Proxy-Connection: Keep-Alive\r\n"
                            b"Content-Length: 4\r\n\r\nauth"
                        )
                    elif step == 1:
                        t2 = base64.b64encode(b"NTLMSSP\x00TYPE2").decode("ascii")
                        conn.sendall(
                            f"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            f"Proxy-Authenticate: NTLM {t2}\r\n"
                            f"Proxy-Connection: Keep-Alive\r\n"
                            f"Content-Length: 0\r\n\r\n".encode("ascii")
                        )
                    else:
                        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        t = threading.Thread(target=_proxy, daemon=True)
        t.start()
        try:
            with patch("gijiroku.network._create_sspi_client", side_effect=_FakeSSPIClient):
                c = _ProxyAuthHTTPSConnection(
                    "127.0.0.1", port, timeout=5,
                    auth_type="ntlm", proxy_username="CORP\\alice", proxy_password="pw",
                )
                c.set_tunnel("target.example.com", 443)
                c.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
                try:
                    c._tunnel()
                finally:
                    c.close()
        finally:
            t.join(timeout=3)
            srv.close()

        t1 = base64.b64encode(b"NTLMSSP\x00TYPE1").decode("ascii")
        t3 = base64.b64encode(b"NTLMSSP\x00TYPE3").decode("ascii")
        self.assertEqual(seen_auth, ["", f"NTLM {t1}", f"NTLM {t3}"])

    def test_http_urllib_opener_performs_3way_ntlm_handshake(self):
        import socket
        import threading
        import urllib.request

        seen_auth = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _proxy():
            conn, _ = srv.accept()
            with conn:
                for step in range(3):
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        data += chunk
                    text = data.decode("latin-1")
                    auth_line = next(
                        (ln.split(":", 1)[1].strip() for ln in text.splitlines()
                         if ln.lower().startswith("proxy-authorization:")),
                        "",
                    )
                    seen_auth.append(auth_line)
                    if step == 0:
                        conn.sendall(
                            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            b"Proxy-Authenticate: NTLM\r\n"
                            b"Connection: keep-alive\r\n"
                            b"Content-Length: 0\r\n\r\n"
                        )
                    elif step == 1:
                        t2 = base64.b64encode(b"NTLMSSP\x00TYPE2").decode("ascii")
                        conn.sendall(
                            f"HTTP/1.1 407 Proxy Authentication Required\r\n"
                            f"Proxy-Authenticate: NTLM {t2}\r\n"
                            f"Connection: keep-alive\r\n"
                            f"Content-Length: 0\r\n\r\n".encode("ascii")
                        )
                    else:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Length: 7\r\n"
                            b"Connection: close\r\n\r\n"
                            b"OK-NTLM"
                        )

        t = threading.Thread(target=_proxy, daemon=True)
        t.start()
        try:
            opener = build_urllib_opener({
                "mode": "manual",
                "auth_type": "ntlm",
                "url": f"http://127.0.0.1:{port}",
                "no_proxy": DEFAULT_NO_PROXY,
            })
            with patch("gijiroku.network._create_sspi_client", side_effect=_FakeSSPIClient):
                with opener.open(urllib.request.Request("http://example.invalid/hello"), timeout=5) as resp:
                    body = resp.read()
        finally:
            t.join(timeout=3)
            srv.close()

        self.assertEqual(body, b"OK-NTLM")
        t1 = base64.b64encode(b"NTLMSSP\x00TYPE1").decode("ascii")
        t3 = base64.b64encode(b"NTLMSSP\x00TYPE3").decode("ascii")
        self.assertEqual(seen_auth, ["", f"NTLM {t1}", f"NTLM {t3}"])


if __name__ == "__main__":
    unittest.main()
