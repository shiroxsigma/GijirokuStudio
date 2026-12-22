"""Application-scoped proxy and custom CA certificate configuration.

Features:
- Modes: inherit (current env / Windows system proxy), direct (no proxy), manual
- Proxy auth: auto (Basic / Windows SSPI NTLM & Negotiate), Basic, or NTLM-only
- Credentials kept in memory by default, or encrypted per Windows user via DPAPI
- Custom CA bundle (PEM) applied without disabling TLS certificate verification
- Loopback hosts are always bypassed so local Ollama / loopback server stay working
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import fnmatch
import http.client
import ipaddress
import os
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .settings import load_app_settings

NETWORK_MODES = (
    ("現在の通信設定を使う", "inherit"),
    ("プロキシを使わない", "direct"),
    ("プロキシを指定する", "manual"),
)
NETWORK_AUTH_MODES = (
    ("自動（Basic / NTLM・Windows統合認証）", "auto"),
    ("Basic認証", "basic"),
    ("NTLM / Windows統合認証", "ntlm"),
)
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"
DEFAULT_TEST_TARGETS = (
    ("PyPI（Pythonパッケージ）", "https://pypi.org/simple/pip/"),
    ("GitHub", "https://github.com/"),
    ("Hugging Face（モデル配布）", "https://huggingface.co/"),
)

_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "PIP_PROXY",
)
_CA_ENV_KEYS = (
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PIP_CERT", "CURL_CA_BUNDLE",
)
_INITIAL_ENV = {k: os.environ.get(k) for k in (_PROXY_ENV_KEYS + _CA_ENV_KEYS)}
_ACTIVE_NETWORK = None
_ACTIVE_SECRETS: list[str] = []


class NetworkConfigError(ValueError):
    """Raised when proxy or CA settings are invalid."""


def default_network_settings() -> dict:
    return {
        "mode": "inherit",
        "auth_type": "auto",
        "url": "",
        "username": "",
        "password": "",
        "password_protected": "",
        "remember_credentials": False,
        "no_proxy": DEFAULT_NO_PROXY,
        "ca_file": "",
    }


# ----------------------------------------------------------- DPAPI protection

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def protect_secret(value: str) -> str:
    """Encrypt a secret for the current Windows user (DPAPI)."""
    if not value:
        return ""
    if os.name != "nt":
        raise NetworkConfigError("このOSでは認証情報の暗号化保存に対応していません。")
    raw = value.encode("utf-8")
    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DataBlob(len(raw), in_buf)
    out_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob), "GijirokuStudioProxy", None, None, None, 0,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise NetworkConfigError("認証情報の暗号化に失敗しました。")
    try:
        protected = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
    return "dpapi:" + base64.b64encode(protected).decode("ascii")


def unprotect_secret(token: str) -> str:
    """Decrypt a secret previously created by protect_secret()."""
    if not token:
        return ""
    if not isinstance(token, str) or not token.startswith("dpapi:"):
        return ""
    if os.name != "nt":
        return ""
    try:
        raw = base64.b64decode(token[6:].encode("ascii"))
    except Exception:
        return ""
    if not raw:
        return ""
    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DataBlob(len(raw), in_buf)
    out_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0,
        ctypes.byref(out_blob),
    )
    if not ok:
        return ""
    try:
        data = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
    return data.decode("utf-8", errors="replace")


def hide_secrets(text: str, extra_secrets=()) -> str:
    """Redact proxy credentials and tokens from log/error text."""
    result = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1***@", str(text))
    secrets_list = list(_ACTIVE_SECRETS) + [s for s in extra_secrets if s]
    for secret in secrets_list:
        if secret:
            result = result.replace(secret, "***")
    return result


# --------------------------------------------------------- Validation / parse

def normalize_network_settings(raw: dict | None) -> dict:
    """Coerce stored/UI dict into a complete network settings dict."""
    base = default_network_settings()
    if isinstance(raw, dict):
        mode = str(raw.get("mode", base["mode"])).strip().lower()
        base["mode"] = mode if mode in ("inherit", "direct", "manual") else "inherit"
        auth_type = str(raw.get("auth_type", base["auth_type"])).strip().lower()
        base["auth_type"] = auth_type if auth_type in ("auto", "basic", "ntlm") else "auto"
        base["url"] = str(raw.get("url") or "").strip()
        base["username"] = str(raw.get("username") or "")
        base["remember_credentials"] = bool(raw.get("remember_credentials", False))
        base["no_proxy"] = str(raw.get("no_proxy") if raw.get("no_proxy") is not None else DEFAULT_NO_PROXY).strip()
        base["ca_file"] = str(raw.get("ca_file") or "").strip()
        protected = str(raw.get("password_protected") or "")
        base["password_protected"] = protected
        if "password" in raw and raw["password"] is not None:
            base["password"] = str(raw["password"])
        elif protected:
            base["password"] = unprotect_secret(protected)
    return base


def validate_network_settings(raw: dict) -> dict:
    """Validate network settings and return a normalized copy."""
    cfg = normalize_network_settings(raw)
    mode = str((raw or {}).get("mode", cfg["mode"])).strip().lower()
    if mode not in ("inherit", "direct", "manual"):
        raise NetworkConfigError("通信方式を選んでください。")
    cfg["mode"] = mode
    auth_type = str((raw or {}).get("auth_type", cfg["auth_type"])).strip().lower()
    if auth_type not in ("auto", "basic", "ntlm"):
        raise NetworkConfigError("プロキシ認証方式を選んでください。")
    cfg["auth_type"] = auth_type

    if mode == "manual":
        url = cfg["url"]
        try:
            parts = urllib.parse.urlsplit(url)
            port = parts.port
            if (parts.scheme not in ("http", "https") or not parts.hostname
                    or parts.username is not None or parts.password is not None
                    or parts.path not in ("", "/") or "?" in url or "#" in url
                    or "\\" in url or any(ch.isspace() for ch in url)
                    or port == 0):
                raise ValueError
        except ValueError:
            raise NetworkConfigError(
                "プロキシは http://ホスト:ポート の形式で入力し、認証情報は下の欄に分けてください。"
            ) from None
        cfg["url"] = f"{parts.scheme}://{parts.netloc}"
        if cfg["password"] and not cfg["username"]:
            raise NetworkConfigError("プロキシ認証のユーザー名も入力してください。")

    if "\r" in cfg["no_proxy"] or "\n" in cfg["no_proxy"]:
        raise NetworkConfigError("プロキシを使わない宛先はカンマで区切ってください。")

    if cfg["ca_file"]:
        if not os.path.isfile(cfg["ca_file"]):
            raise NetworkConfigError("カスタムCA証明書のPEMファイルが見つかりません。")
        cfg["ca_file"] = os.path.abspath(cfg["ca_file"])

    return cfg


def serialize_network_settings(raw: dict) -> dict:
    """Prepare network settings for writing to settings.json (encrypt or strip secrets)."""
    cfg = validate_network_settings(raw)
    saved = {
        "mode": cfg["mode"],
        "auth_type": cfg["auth_type"],
        "url": cfg["url"],
        "username": "",
        "password_protected": "",
        "remember_credentials": bool(cfg["remember_credentials"]),
        "no_proxy": cfg["no_proxy"] or DEFAULT_NO_PROXY,
        "ca_file": cfg["ca_file"],
    }
    if cfg["mode"] == "manual" and cfg["remember_credentials"]:
        saved["username"] = cfg["username"]
        if cfg["password"]:
            saved["password_protected"] = protect_secret(cfg["password"])
    return saved


def _build_manual_proxy_url(cfg: dict, *, include_auth: bool = True) -> str:
    parts = urllib.parse.urlsplit(cfg["url"])
    if include_auth and cfg["username"] and cfg.get("auth_type", "auto") != "ntlm":
        user = urllib.parse.quote(cfg["username"], safe="")
        pwd = urllib.parse.quote(cfg["password"], safe="")
        auth = f"{user}:{pwd}@" if cfg["password"] else f"{user}@"
        return f"{parts.scheme}://{auth}{parts.netloc}"
    return f"{parts.scheme}://{parts.netloc}"


def _build_no_proxy_list(no_proxy: str) -> list[str]:
    entries = ["localhost", "127.0.0.1", "::1"]
    for part in (no_proxy or "").split(","):
        item = part.strip()
        if item and item not in entries:
            entries.append(item)
    return entries


def _resolve_inherit_proxy(scheme: str = "https") -> str:
    for key in (f"{scheme.upper()}_PROXY", f"{scheme.lower()}_proxy",
                "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = _INITIAL_ENV.get(key)
        if val:
            return val
    try:
        sys_proxies = urllib.request.getproxies()
        return sys_proxies.get(scheme) or sys_proxies.get("https") or sys_proxies.get("http") or ""
    except Exception:
        return ""


def _should_bypass(host: str, no_proxy_entries: list[str]) -> bool:
    if not host:
        return True
    low = host.lower().strip("[]")
    if low == "localhost":
        return True
    try:
        if ipaddress.ip_address(low).is_loopback:
            return True
    except ValueError:
        pass
    for rule in no_proxy_entries:
        r = rule.lower().strip()
        if not r:
            continue
        if r == "*":
            return True
        if r.startswith(".") and (low.endswith(r) or low == r[1:]):
            return True
        if low == r or low.endswith("." + r):
            return True
        if "*" in r and fnmatch.fnmatch(low, r):
            return True
    return False


def _ssl_context(ca_file: str = "") -> ssl.SSLContext:
    if ca_file:
        return ssl.create_default_context(cafile=ca_file)
    env_ca = os.environ.get("SSL_CERT_FILE") or ""
    if env_ca and os.path.isfile(env_ca):
        return ssl.create_default_context(cafile=env_ca)
    return ssl.create_default_context()


# ------------------------------------------------ Windows SSPI (NTLM/Negotiate)

_SEC_E_OK = 0
_SEC_I_CONTINUE_NEEDED = 0x00090312
_SECPKG_CRED_OUTBOUND = 2
_SECURITY_NATIVE_DREP = 0x10
_SECBUFFER_TOKEN = 2
_SECBUFFER_VERSION = 0
_ISC_REQ_ALLOCATE_MEMORY = 0x00000100
_ISC_REQ_CONNECTION = 0x00000800
_SEC_WINNT_AUTH_IDENTITY_UNICODE = 0x2


class _SecHandle(ctypes.Structure):
    _fields_ = [("dwLower", ctypes.c_size_t), ("dwUpper", ctypes.c_size_t)]


class _SecBuffer(ctypes.Structure):
    _fields_ = [
        ("cbBuffer", wintypes.ULONG),
        ("BufferType", wintypes.ULONG),
        ("pvBuffer", ctypes.c_void_p),
    ]


class _SecBufferDesc(ctypes.Structure):
    _fields_ = [
        ("ulVersion", wintypes.ULONG),
        ("cBuffers", wintypes.ULONG),
        ("pBuffers", ctypes.POINTER(_SecBuffer)),
    ]


class _SecWinNTAuthIdentityW(ctypes.Structure):
    _fields_ = [
        ("User", ctypes.c_wchar_p),
        ("UserLength", wintypes.ULONG),
        ("Domain", ctypes.c_wchar_p),
        ("DomainLength", wintypes.ULONG),
        ("Password", ctypes.c_wchar_p),
        ("PasswordLength", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
    ]


_SECUR32 = None


def _get_secur32():
    global _SECUR32
    if os.name != "nt":
        raise NetworkConfigError("NTLM / Windows統合認証は Windows でのみ利用できます。")
    if _SECUR32 is None:
        lib = ctypes.windll.secur32
        lib.AcquireCredentialsHandleW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, wintypes.ULONG, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(_SecHandle), ctypes.POINTER(ctypes.c_int64),
        ]
        lib.AcquireCredentialsHandleW.restype = wintypes.LONG
        lib.InitializeSecurityContextW.argtypes = [
            ctypes.POINTER(_SecHandle), ctypes.POINTER(_SecHandle), ctypes.c_wchar_p,
            wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
            ctypes.POINTER(_SecBufferDesc), wintypes.ULONG,
            ctypes.POINTER(_SecHandle), ctypes.POINTER(_SecBufferDesc),
            ctypes.POINTER(wintypes.ULONG), ctypes.POINTER(ctypes.c_int64),
        ]
        lib.InitializeSecurityContextW.restype = wintypes.LONG
        lib.FreeContextBuffer.argtypes = [ctypes.c_void_p]
        lib.FreeContextBuffer.restype = wintypes.LONG
        lib.DeleteSecurityContext.argtypes = [ctypes.POINTER(_SecHandle)]
        lib.DeleteSecurityContext.restype = wintypes.LONG
        lib.FreeCredentialsHandle.argtypes = [ctypes.POINTER(_SecHandle)]
        lib.FreeCredentialsHandle.restype = wintypes.LONG
        _SECUR32 = lib
    return _SECUR32


def _split_ntlm_username(username: str) -> tuple[str, str]:
    """Split 'DOMAIN\\user' into ('DOMAIN', 'user'); leave UPN/plain user intact."""
    if "\\" in username:
        domain, user = username.split("\\", 1)
        return domain, user
    return "", username


class _WindowsSSPIClient:
    """Windows SSPI client for NTLM and Negotiate (SPNEGO) proxy authentication."""

    def __init__(self, package: str, target_name: str, username: str = "", password: str = ""):
        self._lib = _get_secur32()
        self.package = package
        self.target_name = target_name
        self._cred = _SecHandle()
        self._ctx = _SecHandle()
        self._has_cred = False
        self._has_ctx = False
        self._ident = None

        ident_ptr = None
        if username:
            domain, user = _split_ntlm_username(username)
            self._ident = _SecWinNTAuthIdentityW(
                user, len(user), domain, len(domain),
                password, len(password), _SEC_WINNT_AUTH_IDENTITY_UNICODE,
            )
            ident_ptr = ctypes.byref(self._ident)

        expiry = ctypes.c_int64()
        status = self._lib.AcquireCredentialsHandleW(
            None, package, _SECPKG_CRED_OUTBOUND, None, ident_ptr,
            None, None, ctypes.byref(self._cred), ctypes.byref(expiry),
        )
        if status != _SEC_E_OK:
            raise NetworkConfigError(
                f"Windows SSPI ({package}) 資格情報の取得に失敗しました (0x{status & 0xffffffff:08x})"
            )
        self._has_cred = True

    def step(self, server_token: bytes | None = None) -> bytes:
        in_desc = None
        in_buf_ref = None
        if server_token:
            raw_buf = ctypes.create_string_buffer(server_token, len(server_token))
            in_buf = _SecBuffer(len(server_token), _SECBUFFER_TOKEN, ctypes.cast(raw_buf, ctypes.c_void_p))
            in_desc = _SecBufferDesc(_SECBUFFER_VERSION, 1, ctypes.pointer(in_buf))
            in_buf_ref = (raw_buf, in_buf)

        out_buf = _SecBuffer(0, _SECBUFFER_TOKEN, None)
        out_desc = _SecBufferDesc(_SECBUFFER_VERSION, 1, ctypes.pointer(out_buf))
        attrs = wintypes.ULONG()
        expiry = ctypes.c_int64()
        ctx_in = ctypes.byref(self._ctx) if self._has_ctx else None

        status = self._lib.InitializeSecurityContextW(
            ctypes.byref(self._cred), ctx_in, self.target_name,
            _ISC_REQ_ALLOCATE_MEMORY | _ISC_REQ_CONNECTION,
            0, _SECURITY_NATIVE_DREP,
            ctypes.byref(in_desc) if in_desc is not None else None,
            0, ctypes.byref(self._ctx), ctypes.byref(out_desc),
            ctypes.byref(attrs), ctypes.byref(expiry),
        )
        _ = in_buf_ref  # keep input buffers alive across the C call
        if status not in (_SEC_E_OK, _SEC_I_CONTINUE_NEEDED):
            if out_buf.pvBuffer:
                self._lib.FreeContextBuffer(out_buf.pvBuffer)
            raise NetworkConfigError(
                f"Windows SSPI ({self.package}) 認証トークン生成に失敗しました (0x{status & 0xffffffff:08x})"
            )
        self._has_ctx = True
        try:
            if out_buf.pvBuffer and out_buf.cbBuffer:
                return ctypes.string_at(out_buf.pvBuffer, out_buf.cbBuffer)
            return b""
        finally:
            if out_buf.pvBuffer:
                self._lib.FreeContextBuffer(out_buf.pvBuffer)

    def close(self) -> None:
        if self._has_ctx:
            self._lib.DeleteSecurityContext(ctypes.byref(self._ctx))
            self._has_ctx = False
        if self._has_cred:
            self._lib.FreeCredentialsHandle(ctypes.byref(self._cred))
            self._has_cred = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _parse_proxy_authenticate(header_values: list[str]) -> dict[str, str]:
    """Parse Proxy-Authenticate header(s) into {lowercase_scheme: token_or_params}."""
    schemes: dict[str, str] = {}
    for raw in header_values or ():
        for part in str(raw).split(","):
            s = part.strip()
            if not s:
                continue
            tokens = s.split(None, 1)
            scheme = tokens[0].lower()
            if scheme in ("basic", "ntlm", "negotiate"):
                schemes[scheme] = tokens[1].strip() if len(tokens) > 1 else ""
    return schemes


def _pick_proxy_auth_scheme(offered: dict[str, str], auth_type: str, has_credentials: bool) -> str | None:
    """Select an auth scheme ('Negotiate' | 'NTLM' | 'Basic') from 407 offers."""
    if auth_type == "basic":
        return "Basic" if ("basic" in offered and has_credentials) else None
    if auth_type == "ntlm":
        if "negotiate" in offered:
            return "Negotiate"
        if "ntlm" in offered:
            return "NTLM"
        return None
    # auto: prefer Negotiate / NTLM on Windows; fall back to Basic if credentials exist.
    if os.name == "nt":
        if "negotiate" in offered:
            return "Negotiate"
        if "ntlm" in offered:
            return "NTLM"
    if "basic" in offered and has_credentials:
        return "Basic"
    return None


def _basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _create_sspi_client(scheme: str, proxy_host: str, username: str, password: str):
    return _WindowsSSPIClient(scheme, f"HTTP/{proxy_host}", username=username, password=password)


class _ProxyAuthHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection supporting Basic, NTLM, and Negotiate proxy CONNECT tunnels."""

    def __init__(self, host, port=None, *, auth_type="auto", proxy_username="",
                 proxy_password="", **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._proxy_auth_type = auth_type
        self._proxy_username = proxy_username
        self._proxy_password = proxy_password

    def _reconnect_proxy_socket(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _send_connect(self, extra_headers: dict[str, str] | None = None):
        connect_host = self._tunnel_host
        if ":" in connect_host and not connect_host.startswith("["):
            connect_host = f"[{connect_host}]"
        target = f"{connect_host}:{self._tunnel_port}"
        lines = [
            f"CONNECT {target} HTTP/1.1",
            f"Host: {target}",
            "Proxy-Connection: Keep-Alive",
        ]
        merged = dict(self._tunnel_headers or {})
        if extra_headers:
            merged.update(extra_headers)
        for header, value in merged.items():
            if header.lower() in ("host", "proxy-connection"):
                continue
            lines.append(f"{header}: {value}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        self.sock.sendall(payload)

        resp = self.response_class(self.sock, method="CONNECT")
        version, code, reason = resp._read_status()
        if version == "HTTP/0.9":
            resp.close()
            raise OSError("Proxy returned unsupported HTTP/0.9 response")
        resp.headers = http.client.parse_headers(resp.fp)
        resp.status = code
        resp.reason = reason
        # Drain any 407 error body so the persistent socket stays aligned.
        if code != 200:
            conn_hdr = (resp.headers.get("Connection") or "").lower()
            pconn_hdr = (resp.headers.get("Proxy-Connection") or "").lower()
            will_close = ("close" in conn_hdr) or ("close" in pconn_hdr)
            cl = resp.headers.get("Content-Length")
            te = (resp.headers.get("Transfer-Encoding") or "").lower()
            if cl and cl.isdigit():
                resp.fp.read(int(cl))
            elif "chunked" in te:
                while True:
                    line = resp.fp.readline().strip()
                    if not line:
                        break
                    chunk_len = int(line.split(b";", 1)[0], 16)
                    if chunk_len == 0:
                        while resp.fp.readline() not in (b"\r\n", b"\n", b""):
                            pass
                        break
                    resp.fp.read(chunk_len + 2)
            elif will_close:
                resp.fp.read()
        else:
            will_close = False
        resp.close()
        return code, reason, resp.headers, will_close

    def _tunnel(self):
        auth_type = self._proxy_auth_type
        username = self._proxy_username
        password = self._proxy_password

        initial_headers = {}
        if auth_type == "basic" and username:
            initial_headers["Proxy-Authorization"] = _basic_auth_header(username, password)

        code, reason, headers, will_close = self._send_connect(initial_headers)
        if code == 200:
            return
        if code != 407:
            self.close()
            raise OSError(f"Tunnel connection failed: {code} {reason.strip()}")

        offered = _parse_proxy_authenticate(headers.get_all("Proxy-Authenticate") or [])
        scheme = _pick_proxy_auth_scheme(offered, auth_type, bool(username))
        if scheme is None:
            self.close()
            raise OSError(f"Tunnel connection failed: {code} {reason.strip()}")

        if will_close:
            self._reconnect_proxy_socket()

        if scheme == "Basic":
            code, reason, _headers, _ = self._send_connect(
                {"Proxy-Authorization": _basic_auth_header(username, password)}
            )
            if code == 200:
                return
            self.close()
            raise OSError(f"Tunnel connection failed: {code} {reason.strip()}")

        # NTLM / Negotiate multi-leg handshake over one persistent proxy socket.
        with _create_sspi_client(scheme, self.host, username, password) as sspi:
            token = sspi.step(None)
            for _ in range(4):
                auth_val = f"{scheme} {base64.b64encode(token).decode('ascii')}"
                code, reason, headers, will_close = self._send_connect(
                    {"Proxy-Authorization": auth_val}
                )
                if code == 200:
                    return
                if code != 407 or will_close:
                    break
                next_offered = _parse_proxy_authenticate(
                    headers.get_all("Proxy-Authenticate") or []
                )
                challenge_b64 = next_offered.get(scheme.lower(), "")
                if not challenge_b64:
                    break
                token = sspi.step(base64.b64decode(challenge_b64))
                if not token:
                    break

        self.close()
        raise OSError(f"Tunnel connection failed: {code} {reason.strip()}")


class _BypassProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler that honors an explicit no_proxy bypass list."""

    def __init__(self, proxies, bypass_entries):
        super().__init__(proxies)
        self._bypass_entries = list(bypass_entries)

    def proxy_open(self, req, proxy, type):
        host = urllib.parse.urlsplit(req.full_url).hostname or ""
        if _should_bypass(host, self._bypass_entries):
            return None
        return super().proxy_open(req, proxy, type)


class _ProxyAuthHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler using _ProxyAuthHTTPSConnection for Basic/NTLM/Negotiate tunnels."""

    def __init__(self, context=None, *, auth_type="auto", proxy_username="", proxy_password=""):
        super().__init__(context=context)
        self._proxy_auth_type = auth_type
        self._proxy_username = proxy_username
        self._proxy_password = proxy_password

    def https_open(self, req):
        def _factory(host, **kwargs):
            return _ProxyAuthHTTPSConnection(
                host,
                auth_type=self._proxy_auth_type,
                proxy_username=self._proxy_username,
                proxy_password=self._proxy_password,
                **kwargs,
            )

        return self.do_open(_factory, req, context=self._context)


class _ProxyAuthHTTPHandler(urllib.request.HTTPHandler):
    """HTTPHandler supporting persistent-connection 407 Basic/NTLM/Negotiate proxy auth."""

    def __init__(self, *, auth_type="auto", proxy_username="", proxy_password=""):
        super().__init__()
        self._proxy_auth_type = auth_type
        self._proxy_username = proxy_username
        self._proxy_password = proxy_password

    def http_open(self, req):
        if not req.host or not req.selector.startswith(("http://", "https://")):
            return super().http_open(req)
        return self._open_proxied_http(req)

    def _open_proxied_http(self, req):
        proxy_host = req.host
        method = req.get_method()
        body = req.data
        base_headers = {k: v for k, v in req.header_items() if k.lower() != "proxy-authorization"}
        base_headers.setdefault("Proxy-Connection", "Keep-Alive")
        base_headers["Connection"] = "keep-alive"
        if body is not None and "Content-length" not in base_headers and "Content-Length" not in base_headers:
            base_headers["Content-Length"] = str(len(body))

        conn = http.client.HTTPConnection(proxy_host, timeout=req.timeout)

        def _send(extra_headers=None):
            hdrs = dict(base_headers)
            if extra_headers:
                hdrs.update(extra_headers)
            conn.request(method, req.selector, body=body, headers=hdrs)
            return conn.getresponse()

        def _wrap(resp):
            resp.url = req.get_full_url()
            resp.msg = resp.reason
            conn.sock = None  # hand socket lifetime to resp, matching urllib AbstractHTTPHandler
            if resp.status >= 400:
                return self.parent.error("http", req, resp, resp.status, resp.reason, resp.headers)
            return resp

        initial_headers = {}
        if self._proxy_auth_type == "basic" and self._proxy_username:
            initial_headers["Proxy-Authorization"] = _basic_auth_header(
                self._proxy_username, self._proxy_password
            )

        resp = _send(initial_headers)
        if resp.status != 407:
            return _wrap(resp)

        offered = _parse_proxy_authenticate(resp.headers.get_all("Proxy-Authenticate") or [])
        scheme = _pick_proxy_auth_scheme(
            offered, self._proxy_auth_type, bool(self._proxy_username)
        )
        if scheme is None:
            return _wrap(resp)

        resp.read()
        if resp.will_close:
            conn.close()
            conn = http.client.HTTPConnection(proxy_host, timeout=req.timeout)

        if scheme == "Basic":
            resp = _send({
                "Proxy-Authorization": _basic_auth_header(
                    self._proxy_username, self._proxy_password
                )
            })
            return _wrap(resp)

        host_only = urllib.parse.urlsplit(f"http://{proxy_host}").hostname or proxy_host
        with _create_sspi_client(
            scheme, host_only, self._proxy_username, self._proxy_password
        ) as sspi:
            token = sspi.step(None)
            for _ in range(4):
                auth_val = f"{scheme} {base64.b64encode(token).decode('ascii')}"
                resp = _send({"Proxy-Authorization": auth_val})
                if resp.status != 407:
                    return _wrap(resp)
                next_offered = _parse_proxy_authenticate(
                    resp.headers.get_all("Proxy-Authenticate") or []
                )
                challenge_b64 = next_offered.get(scheme.lower(), "")
                resp.read()
                if resp.will_close or not challenge_b64:
                    break
                token = sspi.step(base64.b64decode(challenge_b64))
                if not token:
                    break
        return _wrap(resp)


def _strip_proxy_credentials(proxy_url: str) -> tuple[str, str, str]:
    """Return (clean_proxy_url, username, password) from a proxy URL."""
    parts = urllib.parse.urlsplit(proxy_url)
    username = urllib.parse.unquote(parts.username) if parts.username is not None else ""
    password = urllib.parse.unquote(parts.password) if parts.password is not None else ""
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    clean = f"{parts.scheme}://{netloc}" if parts.scheme and netloc else proxy_url
    return clean, username, password


def build_urllib_opener(cfg: dict) -> urllib.request.OpenerDirector:
    """Build a urllib opener honoring proxy mode, Basic/NTLM auth, no_proxy, and custom CA."""
    cfg = validate_network_settings(cfg)
    bypass = _build_no_proxy_list(cfg["no_proxy"])
    auth_type = cfg["auth_type"]
    proxy_user = cfg["username"]
    proxy_pass = cfg["password"]
    handlers = []
    if cfg["mode"] == "direct":
        handlers.append(urllib.request.ProxyHandler({}))
    elif cfg["mode"] == "manual":
        clean_proxy = _build_manual_proxy_url(cfg, include_auth=False)
        handlers.append(_BypassProxyHandler({"http": clean_proxy, "https": clean_proxy}, bypass))
    else:
        proxies = {}
        for scheme in ("http", "https"):
            resolved = _resolve_inherit_proxy(scheme)
            if resolved:
                clean, env_user, env_pass = _strip_proxy_credentials(resolved)
                proxies[scheme] = clean
                if not proxy_user and env_user:
                    proxy_user, proxy_pass = env_user, env_pass
        handlers.append(_BypassProxyHandler(proxies, bypass))
    handlers.append(_ProxyAuthHTTPHandler(
        auth_type=auth_type, proxy_username=proxy_user, proxy_password=proxy_pass,
    ))
    handlers.append(_ProxyAuthHTTPSHandler(
        context=_ssl_context(cfg["ca_file"]),
        auth_type=auth_type, proxy_username=proxy_user, proxy_password=proxy_pass,
    ))
    return urllib.request.build_opener(*handlers)


def apply_network_settings(raw: dict) -> dict:
    """Apply network settings to process env vars and urllib's default opener."""
    global _ACTIVE_NETWORK, _ACTIVE_SECRETS
    cfg = validate_network_settings(raw)

    # Restore original environment before applying the new mode.
    for key, original in _INITIAL_ENV.items():
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original

    secrets_list: list[str] = []
    if cfg["mode"] == "manual":
        proxy_url = _build_manual_proxy_url(cfg)
        if cfg["password"]:
            secrets_list.extend((cfg["password"], urllib.parse.quote(cfg["password"], safe="")))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "PIP_PROXY"):
            os.environ[key] = proxy_url
        os.environ.pop("ALL_PROXY", None)
        os.environ.pop("all_proxy", None)
        no_proxy = ",".join(_build_no_proxy_list(cfg["no_proxy"]))
        os.environ["NO_PROXY"] = no_proxy
        os.environ["no_proxy"] = no_proxy
    elif cfg["mode"] == "direct":
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy", "PIP_PROXY"):
            os.environ.pop(key, None)
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"
    else:
        # inherit: preserve initial env vars and ensure local bypass is present.
        no_proxy = ",".join(_build_no_proxy_list(
            cfg["no_proxy"] or (_INITIAL_ENV.get("NO_PROXY") or "")))
        os.environ["NO_PROXY"] = no_proxy
        os.environ["no_proxy"] = no_proxy

    if cfg["ca_file"]:
        for key in _CA_ENV_KEYS:
            os.environ[key] = cfg["ca_file"]

    urllib.request.install_opener(build_urllib_opener(cfg))
    _ACTIVE_NETWORK = cfg
    _ACTIVE_SECRETS = secrets_list
    return cfg


def get_active_network_settings() -> dict:
    if _ACTIVE_NETWORK is not None:
        return dict(_ACTIVE_NETWORK)
    return normalize_network_settings(load_app_settings().get("network"))


def apply_saved_network_settings() -> dict:
    """Load network settings from settings.json and apply them if valid."""
    raw = load_app_settings().get("network")
    if not isinstance(raw, dict):
        return apply_network_settings(default_network_settings())
    try:
        return apply_network_settings(raw)
    except NetworkConfigError:
        return apply_network_settings(default_network_settings())


def resolve_proxy_for_url(url: str, cfg: dict | None = None) -> str:
    """Return the effective proxy URL for `url`, or '' if direct."""
    cfg = validate_network_settings(cfg) if cfg is not None else get_active_network_settings()
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if cfg["mode"] == "direct":
        return ""
    bypass = _build_no_proxy_list(cfg["no_proxy"])
    if _should_bypass(host, bypass):
        return ""
    if cfg["mode"] == "manual":
        return _build_manual_proxy_url(cfg)
    return _resolve_inherit_proxy(parts.scheme or "https")


def open_http_connection(url: str, timeout: float = 30, cfg: dict | None = None):
    """Open an http.client connection honoring proxy & custom CA settings.

    Returns (connection, request_target_prefix, extra_headers).
    For direct or HTTPS-tunnelled requests, request_target_prefix is ''.
    For plain HTTP via proxy, request_target_prefix is 'http://host:port'.
    """
    active = validate_network_settings(cfg) if cfg is not None else get_active_network_settings()
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname
    port = parts.port or (443 if scheme == "https" else 80)
    proxy_url = resolve_proxy_for_url(url, active)
    context = _ssl_context(active["ca_file"]) if scheme == "https" else None

    if not proxy_url:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=context), "", {}
        return http.client.HTTPConnection(host, port, timeout=timeout), "", {}

    proxy = urllib.parse.urlsplit(proxy_url)
    proxy_host = proxy.hostname
    proxy_port = proxy.port or (443 if proxy.scheme == "https" else 8080)
    auth_type = active["auth_type"]
    proxy_user = (
        urllib.parse.unquote(proxy.username)
        if proxy.username is not None else active["username"]
    )
    proxy_pass = (
        urllib.parse.unquote(proxy.password or "")
        if proxy.username is not None else active["password"]
    )
    proxy_headers = {}
    if proxy_user and auth_type != "ntlm":
        proxy_headers["Proxy-Authorization"] = _basic_auth_header(proxy_user, proxy_pass)

    if scheme == "https":
        if auth_type == "basic":
            conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=context)
            conn.set_tunnel(host, port, headers=proxy_headers or None)
        else:
            conn = _ProxyAuthHTTPSConnection(
                proxy_host, proxy_port, timeout=timeout, context=context,
                auth_type=auth_type, proxy_username=proxy_user, proxy_password=proxy_pass,
            )
            conn.set_tunnel(host, port)
        return conn, "", {}

    conn = http.client.HTTPConnection(proxy_host, proxy_port, timeout=timeout)
    return conn, f"{scheme}://{parts.netloc}", proxy_headers


def test_network_connectivity(raw: dict, targets=DEFAULT_TEST_TARGETS, timeout: float = 15):
    """Probe target URLs using the given (possibly unsaved) network settings.

    Returns list of (name, url, ok, detail).
    """
    cfg = validate_network_settings(raw)
    opener = build_urllib_opener(cfg)
    secrets_list = [cfg["password"]] if cfg.get("password") else []
    results = []
    for name, url in targets:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "GijirokuStudio"})
        try:
            with opener.open(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
                results.append((name, url, True, f"HTTP {code}"))
        except urllib.error.HTTPError as exc:
            # 405 Method Not Allowed on HEAD still proves TLS/proxy reachability.
            if exc.code in (405, 403):
                results.append((name, url, True, f"HTTP {exc.code}"))
            else:
                results.append((name, url, False, hide_secrets(f"HTTP {exc.code}: {exc.reason}", secrets_list)))
        except Exception as exc:
            results.append((name, url, False, hide_secrets(str(exc), secrets_list)))
    return results
