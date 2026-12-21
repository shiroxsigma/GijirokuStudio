"""Loopback HTTP service for testing remote meeting processing."""

import html
import json
import os
import re
import secrets
import socket
import tempfile
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .server_jobs import (
    MAX_ARCHIVE_BYTES,
    RECORDING_IMAGE_NAME,
    InvalidRecording,
    JobStore,
    RecordingConflict,
)


HOST = "127.0.0.1"
CHUNK_SIZE = 1024 * 1024
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
RECORDING_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
API_ROUTE = re.compile(rf"/api/v1/recordings/({RECORDING_ID})")
MEETING_ROUTE = re.compile(rf"/meetings/({RECORDING_ID})/([^/]+)")
FILE_TYPES = {
    "meeting_report.html": "text/html; charset=utf-8",
    "audio_main.mp3": "audio/mpeg",
    "audio_main.wav": "audio/wav",
}
HTML_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SHARE_PAGE = """<h1>議事録を開く</h1>
<p id="message">サーバーが発行した共有URLを開いてください。</p>
<script>
const token = location.hash.slice(1);
if (token) {
  history.replaceState(null, "", "/share");
  const message = document.getElementById("message");
  message.textContent = "共有リンクを確認しています。";
  fetch("/share", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({token})
  }).then(response => {
    if (response.ok) location.replace("/meetings/");
    else message.textContent = "共有リンクを確認できません。";
  }).catch(() => {
    message.textContent = "サーバーに接続できません。";
  });
}
</script>
"""


def _matches_token(received, expected):
    return isinstance(received, str) and secrets.compare_digest(
        received.encode("utf-8", errors="surrogatepass"), expected.encode("ascii")
    )


def _byte_range(value, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if size == 0 or not match:
        return None
    first, last = match.groups()
    if not first:
        if not last or int(last) == 0:
            return None
        return max(0, size - int(last)), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


class _Handler(BaseHTTPRequestHandler):
    timeout = 30
    body_read = False

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass
        finally:
            if getattr(self, "command", None) in {"POST", "PUT"} and not self.body_read:
                self._close_rejected_upload()

    def _close_rejected_upload(self):
        # An immediate close with unread request data can reset the response on Windows.
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(0.1)
            self.connection.recv(65536)
        except OSError:
            pass

    def log_message(self, format, *args):
        pass

    def _begin(self, status, content_type, length, headers=()):
        self.send_response(status)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy", HTML_POLICY)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()

    def _send(self, status, content_type, body=b"", headers=()):
        self._begin(status, content_type, len(body), headers)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload, headers=()):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body, headers)

    def _page(self, status, title, body):
        page = (
            '<!doctype html><html lang="ja"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{html.escape(title)}</title><main>{body}</main></html>'
        )
        self._send(status, "text/html; charset=utf-8", page.encode("utf-8"))

    def _redirect(self, path):
        self._send(HTTPStatus.SEE_OTHER, "text/plain; charset=utf-8", headers=(("Location", path),))

    def _allowed_hosts(self):
        port = self.server.server_port
        hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update((HOST, "localhost"))
        for extra in getattr(self.server, "public_hosts", ()):
            hosts.add(extra)
        return hosts

    def _path(self):
        if self.headers.get("Host") not in self._allowed_hosts():
            self._json(HTTPStatus.FORBIDDEN, {"error": "許可されたホストから接続してください。"})
            return None
        return self.path.partition("?")[0]

    def _upload_authorized(self):
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and _matches_token(token, self.server.upload_token):
            return True
        self._json(HTTPStatus.UNAUTHORIZED, {"error": "送信トークンを確認してください。"},
                   (("WWW-Authenticate", "Bearer"),))
        return False

    def _view_authorized(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("gijiroku_view")
        except CookieError:
            return False
        return bool(cookie and _matches_token(cookie.value, self.server.view_session))

    def _length(self, maximum):
        values = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(values) > 1:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length を確認してください。"})
            return None
        if not values:
            self._json(HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length が必要です。"})
            return None
        if not re.fullmatch(r"[0-9]{1,20}", values[0]) or int(values[0]) == 0:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length を確認してください。"})
            return None
        length = int(values[0])
        if length > maximum:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "許容サイズを超えています。"})
            return None
        return length

    def do_POST(self):
        path = self._path()
        if path is None:
            return
        if path != "/share":
            self._json(HTTPStatus.NOT_FOUND, {"error": "URLが見つかりません。"})
            return
        origin = self.headers.get("Origin")
        host = self.headers["Host"]
        allowed_origins = {f"http://{host}"}
        if host in getattr(self.server, "public_hosts", ()) or getattr(self.server, "secure_cookies", False):
            allowed_origins.add(f"https://{host}")
        if origin is not None and origin not in allowed_origins:
            self._json(HTTPStatus.FORBIDDEN, {"error": "共有ページから開いてください。"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSONが必要です。"})
            return
        length = self._length(4096)
        if length is None:
            return
        try:
            body = self.rfile.read(length)
            self.body_read = True
            payload = json.loads(body) if len(body) == length else None
        except (ValueError, RecursionError):
            payload = None
        token = payload.get("token") if isinstance(payload, dict) else None
        if not _matches_token(token, self.server.view_token):
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "共有リンクを確認してください。"})
            return
        cookie = f"gijiroku_view={self.server.view_session}; Path=/meetings/; HttpOnly; SameSite=Lax"
        if getattr(self.server, "secure_cookies", False):
            cookie += "; Secure"
        self._send(HTTPStatus.NO_CONTENT, "text/plain; charset=utf-8", headers=(("Set-Cookie", cookie),))

    def do_PUT(self):
        path = self._path()
        if path is None:
            return
        match = API_ROUTE.fullmatch(path)
        if not match:
            self._json(HTTPStatus.NOT_FOUND, {"error": "URLが見つかりません。"})
            return
        if not self._upload_authorized():
            return
        if self.headers.get_content_type() != "application/zip":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "ZIPファイルが必要です。"})
            return
        remaining = self._length(MAX_ARCHIVE_BYTES)
        if remaining is None:
            return
        try:
            with tempfile.TemporaryDirectory(prefix=".upload-", dir=self.server.data_dir) as tmp:
                archive = Path(tmp) / "recording.zip"
                with archive.open("wb") as target:
                    while remaining:
                        chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            self._json(HTTPStatus.BAD_REQUEST, {"error": "送信が中断されました。"})
                            return
                        target.write(chunk)
                        remaining -= len(chunk)
                self.body_read = True
                result = self.server.jobs.submit(match[1], archive)
        except (TimeoutError, ConnectionError):
            return
        except RecordingConflict as exc:
            self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except InvalidRecording as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except OSError:
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "記録を保存できませんでした。"})
            return
        self._json(HTTPStatus.ACCEPTED, result)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self._path()
        if path is None:
            return
        match = API_ROUTE.fullmatch(path)
        if match:
            if self._upload_authorized():
                job = self.server.jobs.get(match[1])
                if job is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "記録が見つかりません。"})
                else:
                    self._json(HTTPStatus.OK, job)
            return
        if path in {"/", "/meetings"}:
            self._redirect("/meetings/")
        elif path == "/share":
            self._page(HTTPStatus.OK, "議事録を開く", SHARE_PAGE)
        elif path.startswith("/meetings/"):
            self._show_meeting(path)
        else:
            self._page(HTTPStatus.NOT_FOUND, "ページが見つかりません", "<h1>ページが見つかりません</h1>")

    def _show_meeting(self, path):
        if not self._view_authorized():
            self._redirect("/share")
            return
        if path == "/meetings/":
            items = []
            for job in self.server.jobs.list_completed():
                name = html.escape(job.get("meeting_name") or "会議記録")
                url = f"/meetings/{job['id']}/meeting_report.html"
                date = html.escape(job.get("started_at") or "")
                items.append(f'<li><a href="{url}">{name}</a> {date}</li>')
            listing = f"<ul>{''.join(items)}</ul>" if items else "<p>完了した会議はまだありません。</p>"
            self._page(HTTPStatus.OK, "会議一覧", f"<h1>会議一覧</h1>{listing}")
            return
        match = MEETING_ROUTE.fullmatch(path)
        if match:
            recording_id, name = match.groups()
            content_type = FILE_TYPES.get(name)
            if not content_type and RECORDING_IMAGE_NAME.fullmatch(name):
                content_type = "image/png" if name.lower().endswith(".png") else "image/jpeg"
            folder = self.server.jobs.folder(recording_id) if content_type else None
            if folder is not None and self._send_file(folder / name, content_type):
                return
        self._page(HTTPStatus.NOT_FOUND, "会議が見つかりません", "<h1>会議が見つかりません</h1>")

    def _send_file(self, path, content_type):
        try:
            source = path.open("rb")
        except OSError:
            return False
        with source:
            size = os.fstat(source.fileno()).st_size
            start, length = 0, size
            status = HTTPStatus.OK
            headers = []
            if content_type.startswith("audio/"):
                headers.append(("Accept-Ranges", "bytes"))
                requested_range = self.headers.get("Range") if self.command == "GET" else None
                if requested_range is not None:
                    bounds = _byte_range(requested_range, size)
                    if bounds is None:
                        headers.append(("Content-Range", f"bytes */{size}"))
                        self._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, content_type,
                                   headers=headers)
                        return True
                    start, end = bounds
                    length = end - start + 1
                    status = HTTPStatus.PARTIAL_CONTENT
                    headers.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            self._begin(status, content_type, length, headers)
            if self.command != "HEAD":
                source.seek(start)
                while length:
                    chunk = source.read(min(CHUNK_SIZE, length))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    length -= len(chunk)
        return True


def serve(data_dir, port, upload_token, view_token, backend=None, reports_dir=None,
          *, public_hosts=None, secure_cookies=False, allow_ocr=False, allow_summary=False):
    """Serve recordings on IPv4 loopback (optionally behind an HTTPS reverse proxy)."""
    if not all(isinstance(token, str) and TOKEN_PATTERN.fullmatch(token)
               for token in (upload_token, view_token)):
        raise ValueError("送信・閲覧トークンには英数字、ハイフン、アンダースコアを使用してください。")
    if _matches_token(upload_token, view_token):
        raise ValueError("送信トークンと閲覧トークンには別々の値を設定してください。")
    cleaned_hosts = tuple(h.strip() for h in (public_hosts or ()) if h and h.strip())
    for host in cleaned_hosts:
        if any(c.isspace() or c in "/\\?#" for c in host):
            raise ValueError(f"公開ホスト名の形式が正しくありません: {host}")
    root = Path(data_dir).resolve()
    jobs = None
    try:
        with ThreadingHTTPServer((HOST, port), _Handler) as server:
            server.daemon_threads = False
            server.data_dir = root
            server.upload_token = upload_token
            server.view_token = view_token
            server.view_session = secrets.token_urlsafe(32)
            server.public_hosts = cleaned_hosts
            server.secure_cookies = bool(secure_cookies or cleaned_hosts)
            jobs = server.jobs = JobStore(
                root, backend=backend, reports_dir=reports_dir,
                allow_ocr=allow_ocr, allow_summary=allow_summary)
            print(f"ローカルサーバー http://{HOST}:{server.server_port}/share", flush=True)
            if cleaned_hosts:
                print(f"許可公開ホスト {', '.join(cleaned_hosts)} (Secure Cookie有効)", flush=True)
            print(f"議事録の保存先 {jobs.results}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if jobs is not None:
            jobs.close()
