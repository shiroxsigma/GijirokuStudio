"""Application-scoped proxy and custom CA certificate configuration.

Features:
- Modes: inherit (current env / Windows system proxy), direct (no proxy), manual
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
            raise NetworkConfigError("社内CA証明書のPEMファイルが見つかりません。")
        cfg["ca_file"] = os.path.abspath(cfg["ca_file"])

    return cfg


def serialize_network_settings(raw: dict) -> dict:
    """Prepare network settings for writing to settings.json (encrypt or strip secrets)."""
    cfg = validate_network_settings(raw)
    saved = {
        "mode": cfg["mode"],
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


def _build_manual_proxy_url(cfg: dict) -> str:
    parts = urllib.parse.urlsplit(cfg["url"])
    if cfg["username"]:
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


def build_urllib_opener(cfg: dict) -> urllib.request.OpenerDirector:
    """Build a urllib opener honoring proxy mode, no_proxy, and custom CA."""
    cfg = validate_network_settings(cfg)
    bypass = _build_no_proxy_list(cfg["no_proxy"])
    handlers = []
    if cfg["mode"] == "direct":
        handlers.append(urllib.request.ProxyHandler({}))
    elif cfg["mode"] == "manual":
        proxy_url = _build_manual_proxy_url(cfg)
        handlers.append(_BypassProxyHandler({"http": proxy_url, "https": proxy_url}, bypass))
    else:
        proxies = {}
        for scheme in ("http", "https"):
            resolved = _resolve_inherit_proxy(scheme)
            if resolved:
                proxies[scheme] = resolved
        handlers.append(_BypassProxyHandler(proxies, bypass))
    handlers.append(urllib.request.HTTPSHandler(context=_ssl_context(cfg["ca_file"])))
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
    proxy_headers = {}
    if proxy.username is not None:
        user = urllib.parse.unquote(proxy.username)
        pwd = urllib.parse.unquote(proxy.password or "")
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        proxy_headers["Proxy-Authorization"] = f"Basic {token}"

    if scheme == "https":
        conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=context)
        conn.set_tunnel(host, port, headers=proxy_headers or None)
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
