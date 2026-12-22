"""Send saved desktop recordings to a GijirokuStudio server."""

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import urlsplit
import uuid
import zipfile

from .network import open_http_connection
from .paths import ROLE_TRACK_SELF, ROLE_TRACK_OTHER
from .postprocess.data import _read_metadata


_ID_FILE = ".gijiroku-recording-id"
_STATUS_TIMEOUT = 30
_UPLOAD_TIMEOUT = 300
_MAIN_AUDIO = ("audio_main.mp3", "audio_main.wav")
_ROLE_AUDIO = (ROLE_TRACK_SELF, ROLE_TRACK_OTHER)
_LOG_FILES = ("snapshots.jsonl", "markers.jsonl", "language_segments.jsonl")
_METADATA_KEYS = ("MEETING_NAME", "START_TIME_EPOCH", "START_TIME_STR", "LANGUAGE")
_IMAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\.(?:jpg|jpeg|png)", re.ASCII | re.IGNORECASE)


class ServerClientError(Exception):
    """An upload or a status lookup could not be completed."""


def normalize_server_url(value):
    """Accept an HTTP(S) origin without credentials or a share-link token."""
    value = value.strip()
    try:
        parts = urlsplit(value)
        port = parts.port
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/") or "?" in value or "#" in value
                or "\\" in value or any(char.isspace() for char in value)
                or port == 0):
            raise ValueError
    except ValueError:
        raise ServerClientError(
            "サーバーのアドレスを http://127.0.0.1:8443 の形式で入力してください。"
        ) from None
    if parts.scheme == "http":
        if parts.hostname == "localhost":
            return f"http://127.0.0.1:{port}" if port is not None else "http://127.0.0.1"
        try:
            if ipaddress.ip_address(parts.hostname).is_loopback:
                return f"http://{parts.netloc}"
        except ValueError:
            pass
        raise ServerClientError("別のPCに接続する場合は https:// のアドレスを指定してください。")
    return f"{parts.scheme}://{parts.netloc}"


def validate_upload_token(value):
    token = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", token):
        raise ServerClientError("サーバーで設定した送信用トークンを入力してください。")
    return token


def _recording_id(folder):
    path = folder / _ID_FILE
    if not path.exists():
        # Publish a complete ID with an operation that preserves a concurrent writer's ID.
        with tempfile.TemporaryDirectory(dir=folder) as temp_dir:
            candidate = Path(temp_dir) / _ID_FILE
            candidate.write_text(f"{uuid.uuid4()}\n", encoding="ascii")
            try:
                if os.name == "nt":
                    candidate.rename(path)
                else:
                    os.link(candidate, path)
            except FileExistsError:
                pass
    try:
        return str(uuid.UUID(path.read_text(encoding="ascii").strip()))
    except ValueError:
        raise ServerClientError("ローカルの送信用録音IDが壊れています。") from None


def _recording_files(folder):
    fixed_names = set(_MAIN_AUDIO + _ROLE_AUDIO + _LOG_FILES)
    files = {path.name: path for path in folder.iterdir()
             if (path.name in fixed_names or _IMAGE_NAME.fullmatch(path.name))
             and not path.is_symlink() and path.is_file() and path.stat().st_size > 0}
    main = next((files[name] for name in _MAIN_AUDIO if name in files), None)
    if main is None:
        raise ServerClientError("保存済みの録音音声（audio_main.mp3 または audio_main.wav）がありません。")
    result = [main]
    if all(name in files for name in _ROLE_AUDIO):
        result.extend(files[name] for name in _ROLE_AUDIO)
    result.extend(files[name] for name in _LOG_FILES if name in files)
    result.extend(files[name] for name in sorted(files) if _IMAGE_NAME.fullmatch(name))
    return result


def _write_recording_zip(folder, files, destination):
    metadata = {} if (folder / "metadata.txt").is_symlink() else _read_metadata(folder)
    safe_metadata = "".join(f"{key}={metadata[key]}\n" for key in _METADATA_KEYS if key in metadata)
    with zipfile.ZipFile(destination, "w") as archive:
        if safe_metadata:
            archive.writestr(zipfile.ZipInfo("metadata.txt"), safe_metadata.encode("utf-8"))
        for path in files:
            with path.open("rb") as source, archive.open(zipfile.ZipInfo(path.name), "w") as member:
                shutil.copyfileobj(source, member, length=256 * 1024)


def _request(url, token, recording_id, method, body=None):
    timeout = _UPLOAD_TIMEOUT if body is not None else _STATUS_TIMEOUT
    connection, target_prefix, extra_headers = open_http_connection(url, timeout=timeout)
    headers = {"Authorization": f"Bearer {token}", **extra_headers}
    if body is not None:
        headers.update({"Content-Type": "application/zip",
                        "Content-Length": str(os.fstat(body.fileno()).st_size)})
    try:
        connection.request(
            method, f"{target_prefix}/api/v1/recordings/{recording_id}",
            body=body, headers=headers)
        with connection.getresponse() as response:
            if method == "GET" and response.status == 404:
                return None
            if response.status not in (200, 201, 202):
                messages = {
                    400: "サーバーが録音ファイルを受け付けませんでした。",
                    401: "送信用トークンが一致しません。",
                    403: "サーバーがこの操作を許可していません。",
                    409: "この録音IDは別の内容で登録済みです。",
                    413: "録音の容量がサーバーの上限を超えています。",
                    507: "サーバーの保存領域が不足しています。",
                }
                raise ServerClientError(messages.get(response.status, f"サーバーエラー（HTTP {response.status}）"))
            state = json.loads(response.read(64 * 1024))
            if (not isinstance(state, dict) or state.get("id") != recording_id
                    or state.get("state") not in ("queued", "running", "completed", "failed")):
                raise ValueError
            return state
    except (OSError, http.client.HTTPException):
        raise ServerClientError("サーバーに接続できませんでした。アドレスと接続状態を確認してください。") from None
    except ValueError:
        raise ServerClientError("サーバーから処理状況を取得できませんでした。") from None
    finally:
        connection.close()


def submit_recording(folder, server_url, upload_token, on_upload=None):
    """Return the server state. Keep the local ID so a later attempt finds the same job."""
    url = normalize_server_url(server_url)
    token = validate_upload_token(upload_token)
    folder = Path(folder)
    try:
        files = _recording_files(folder)
        recording_id = _recording_id(folder)
        state = _request(url, token, recording_id, "GET")
        if state is not None:
            return state
        if on_upload is not None:
            on_upload()
        with tempfile.TemporaryFile(suffix=".zip") as archive:
            _write_recording_zip(folder, files, archive)
            archive.seek(0)
            return _request(url, token, recording_id, "PUT", archive)
    except (OSError, UnicodeError, zipfile.LargeZipFile):
        raise ServerClientError("録音の送信データを準備できませんでした。") from None


def get_status(server_url, upload_token, recording_id):
    """Current server state of an already submitted recording (None if unknown)."""
    return _request(
        normalize_server_url(server_url),
        validate_upload_token(upload_token),
        recording_id,
        "GET",
    )
