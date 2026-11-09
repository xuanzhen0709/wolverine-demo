#!/usr/bin/env python3
"""One-way synchronization of a flat local directory to Google Drive."""

import argparse
from dataclasses import dataclass
import fcntl
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


API = "https://www.googleapis.com/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,size,md5Checksum,trashed"
CHUNK = 8 * 1024 * 1024


def size_text(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}"
        value /= 1024


def time_text(seconds):
    if seconds is None:
        return "计算中"
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class Progress:
    def __init__(self, label, total, count):
        self.label, self.total, self.count = label, total, count
        self.done = self.files = self.measured = 0
        self.started = time.monotonic()
        self.paused = self.last_print = 0.0
        self.width = 0

    def newline(self):
        if self.width:
            print(file=sys.stderr)
            self.width = 0

    def note(self, message):
        self.newline()
        print(message, file=sys.stderr, flush=True)

    def wait(self, function):
        start = time.monotonic()
        try:
            return function()
        finally:
            self.paused += time.monotonic() - start

    def show(self, name="", force=False):
        now = time.monotonic()
        interval = 0.2 if sys.stderr.isatty() else 5.0
        if not force and now - self.last_print < interval:
            return
        elapsed = now - self.started - self.paused
        speed = self.measured / elapsed if elapsed > 0 else 0
        remaining = max(0, self.total - self.done)
        eta = remaining / speed if speed > 0 else None
        if self.files == self.count:
            eta = 0
        ratio = self.done / self.total if self.total else self.files / max(1, self.count)
        bar = "#" * int(ratio * 20) + "-" * (20 - int(ratio * 20))
        line = (
            f"{self.label} [{bar}] {ratio:6.2%} | 文件 {self.files}/{self.count} | "
            f"{size_text(self.done)}/{size_text(self.total)} | "
            f"{size_text(speed)}/s | 剩余 {time_text(eta)} | {name!r}"
        )
        if sys.stderr.isatty():
            print("\r" + line.ljust(self.width), end="", file=sys.stderr, flush=True)
            self.width = len(line)
        else:
            print(line, file=sys.stderr, flush=True)
        self.last_print = now


class State:
    def __init__(self, path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {"files": {}}

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(self.data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)


@dataclass
class Response:
    status: int
    headers: object
    body: bytes

    def json(self):
        return json.loads(self.body)

    def transient(self):
        if self.status == 0 or self.status == 429 or 500 <= self.status < 600:
            return True
        if self.status == 403:
            return any(e.get("reason") in ("rateLimitExceeded", "userRateLimitExceeded")
                       for e in self.json()["error"].get("errors", []))
        return False


def send(token, method, url, body, headers):
    headers = dict(headers)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, data=body, method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return Response(response.status, response.headers, response.read())
    except urllib.error.HTTPError as exc:
        return Response(exc.code, exc.headers, exc.read())
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
        return Response(0, {}, b"")


class Drive:
    def __init__(self, token, progress, oauth_config=None):
        self.token, self.progress = token, progress
        self.account = None
        self.oauth_config = oauth_config
        self.credentials = json.loads(oauth_config.read_text()) if oauth_config else None
        self.expires_at = 0.0

    def refresh_access_token(self):
        body = urllib.parse.urlencode({
            "client_id": self.credentials["client_id"],
            "client_secret": self.credentials["client_secret"],
            "refresh_token": self.credentials["refresh_token"],
            "grant_type": "refresh_token",
        }).encode()
        attempt = 0
        while True:
            response = send(None, "POST", TOKEN_URL, body,
                            {"Content-Type": "application/x-www-form-urlencoded"})
            if response.status == 0 or response.status == 429 or 500 <= response.status < 600:
                self.backoff(attempt)
                attempt += 1
                continue
            if response.status != 200:
                error = response.json().get("error") if "json" in response.headers.get("Content-Type", "") else None
                if error == "invalid_grant":
                    sys.exit("自动续期失败：refresh_token 已失效或与客户端不匹配。请重新授权并更新凭据；断点已保留。")
                if error in ("invalid_client", "unauthorized_client"):
                    sys.exit("自动续期失败：OAuth 客户端凭据无效。请检查 client_id 和 client_secret。")
                sys.exit(f"自动续期失败：Google OAuth HTTP {response.status}；断点已保留。")
            data = response.json()
            self.token = data["access_token"]
            self.expires_at = time.monotonic() + int(data["expires_in"]) - 60
            if "refresh_token" in data:
                self.credentials["refresh_token"] = data["refresh_token"]
                saved = State(self.oauth_config)
                saved.data = self.credentials
                saved.save()
            self.progress.note("已自动获取新的访问令牌。")
            return

    def renew(self):
        self.progress.note("令牌已过期。请在 OAuth Playground 刷新 Access token，并使用同一账号。")
        self.token = self.progress.wait(lambda: getpass.getpass("新的 access_token（输入隐藏）：").strip())
        if self.account:
            account = self.identity()["user"]["permissionId"]
            if account != self.account:
                sys.exit("新令牌属于不同的 Google 账号，已停止。")

    def backoff(self, attempt):
        if attempt >= 6:
            sys.exit("网络或限流错误持续发生，已保留断点；稍后重新运行同一命令。")
        seconds = min(2 ** attempt, 30)
        self.progress.note(f"请求暂时失败，{seconds} 秒后重试。")
        time.sleep(seconds)

    def request(self, method, url, body=None, headers=None, *, allowed=(), retry=True):
        attempt = 0
        refreshed_after_401 = False
        while True:
            if self.credentials and time.monotonic() >= self.expires_at:
                self.refresh_access_token()
            response = send(self.token, method, url, body, headers or {})
            if response.status == 401:
                if self.credentials:
                    if refreshed_after_401:
                        sys.exit("自动续期后仍收到 HTTP 401，已停止并保留断点；请检查授权。")
                    self.refresh_access_token()
                    refreshed_after_401 = True
                else:
                    self.renew()
                continue
            if response.transient():
                if not retry:
                    return response
                self.backoff(attempt)
                attempt += 1
                continue
            if 200 <= response.status < 300 or response.status in allowed:
                return response
            content_type = response.headers.get("Content-Type", "")
            detail = response.json()["error"]["message"] if "json" in content_type else "请求被拒绝"
            sys.exit(f"Google Drive HTTP {response.status}：{detail}")

    def json_request(self, method, path, data=None, *, allowed=(), **params):
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        body = json.dumps(data).encode() if data is not None else None
        return self.request(method, url, body, {"Content-Type": "application/json"}, allowed=allowed)

    def identity(self):
        return self.json_request("GET", "/about", fields="user(displayName,permissionId),storageQuota").json()

    def new_id(self):
        return self.json_request("GET", "/files/generateIds", count=1, space="drive").json()["ids"][0]

    def get(self, file_id):
        response = self.json_request("GET", "/files/" + file_id, fields=FIELDS, allowed=(404,))
        return None if response.status == 404 else response.json()

    def list(self, query):
        page = ""
        result = []
        while True:
            response = self.json_request(
                "GET", "/files", q=query, spaces="drive", corpora="user", pageSize=1000,
                fields=f"nextPageToken,files({FIELDS})", pageToken=page,
            ).json()
            result.extend(response["files"])
            page = response.get("nextPageToken")
            if not page:
                return result

    def folder(self, path):
        parent = "root"
        for name in path.strip("/").split("/") if path.strip("/") else []:
            escaped = name.replace("\\", "\\\\").replace("'", "\\'")
            matches = self.list(f"'{parent}' in parents and name = '{escaped}' and trashed = false")
            if len(matches) > 1 or (matches and matches[0]["mimeType"] != FOLDER):
                sys.exit(f"Drive 路径无法唯一定位文件夹：{name!r}。请处理同名项目后重试。")
            if matches:
                parent = matches[0]["id"]
            else:
                file_id = self.new_id()
                self.json_request(
                    "POST", "/files", {"id": file_id, "name": name, "mimeType": FOLDER, "parents": [parent]},
                    fields="id", allowed=(409,),
                )
                parent = file_id
                self.progress.note(f"已创建 Drive 文件夹：{name!r}")
        return parent


def signature(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def inventory(source, state):
    paths = []
    for entry in sorted(os.scandir(source), key=lambda e: e.name):
        if not entry.is_file(follow_symlinks=False):
            sys.exit(f"仅支持包含普通文件的目录，发现子目录或链接：{entry.name!r}")
        paths.append(Path(entry.path))
    sizes = [p.stat().st_size for p in paths]
    progress = Progress("本地校验", sum(sizes), len(paths))
    for path in paths:
        current = signature(path)
        saved = state.data["files"].get(path.name)
        if saved and saved["signature"] == current:
            progress.done += current[0]
        else:
            digest = hashlib.md5()
            with path.open("rb") as stream:
                while block := stream.read(CHUNK):
                    digest.update(block)
                    progress.done += len(block)
                    progress.measured += len(block)
                    progress.show(path.name)
            if signature(path) != current:
                sys.exit(f"校验期间文件发生变化：{path.name!r}，请停止写入后重试。")
            state.data["files"][path.name] = {"signature": current, "md5": digest.hexdigest()}
            state.save()
        progress.files += 1
        progress.show(path.name)
    progress.show(force=True)
    progress.newline()
    return paths


def matches(remote, entry):
    return bool(remote and not remote.get("trashed", False)
                and remote.get("size") == str(entry["signature"][0])
                and remote.get("md5Checksum") == entry["md5"])


def clear_session(entry):
    entry.pop("session", None)


def offset_of(response):
    value = response.headers.get("Range")
    return int(value.rsplit("-", 1)[1]) + 1 if value else 0


def metadata_for(path, entry, parent, existing):
    metadata = {"name": path.name, "mimeType": "application/octet-stream"}
    if not existing:
        metadata.update(id=entry["id"], parents=[parent])
    return metadata


def upload_empty(drive, path, entry, parent, existing):
    boundary = uuid.uuid4().hex
    metadata = json.dumps(metadata_for(path, entry, parent, existing)).encode()
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
        + metadata
        + f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n\r\n--{boundary}--\r\n".encode()
    )
    url = UPLOAD_API + ("/" + entry["id"] if existing else "") + "?uploadType=multipart"
    drive.request("PATCH" if existing else "POST", url, body,
                  {"Content-Type": f"multipart/related; boundary={boundary}"}, allowed=(409,))


def upload(drive, path, entry, parent, state, progress, existing):
    total = entry["signature"][0]
    if signature(path) != entry["signature"]:
        sys.exit(f"文件自校验后发生变化：{path.name!r}。请重新运行。")
    if "id" not in entry:
        entry["id"] = drive.new_id()
        state.save()

    if total == 0:
        upload_empty(drive, path, entry, parent, existing)
    else:
        base = progress.done
        failures = 0
        with path.open("rb") as stream:
            complete = False
            while not complete:
                if "session" not in entry:
                    remote = drive.get(entry["id"])
                    if matches(remote, entry):
                        progress.done = base + total
                        break
                    existing = remote is not None
                    metadata = metadata_for(path, entry, parent, existing)
                    url = UPLOAD_API + ("/" + entry["id"] if existing else "")
                    response = drive.request(
                        "PATCH" if existing else "POST", url + "?uploadType=resumable",
                        json.dumps(metadata).encode(),
                        {"Content-Type": "application/json", "X-Upload-Content-Type": "application/octet-stream",
                         "X-Upload-Content-Length": str(total)}, allowed=(409,),
                    )
                    if response.status == 409:
                        drive.backoff(failures)
                        failures += 1
                        continue
                    entry["session"] = response.headers["Location"]
                    state.save()

                response = drive.request(
                    "PUT", entry["session"], b"", {"Content-Range": f"bytes */{total}"},
                    allowed=(308, 404, 410),
                )
                if response.status in (404, 410):
                    clear_session(entry)
                    state.save()
                    drive.backoff(failures)
                    failures += 1
                    continue
                if response.status in (200, 201):
                    progress.done = base + total
                    break
                offset = offset_of(response)
                progress.done = base + offset
                progress.show(path.name, force=True)
                while offset < total:
                    stream.seek(offset)
                    block = stream.read(min(CHUNK, total - offset))
                    if not block:
                        sys.exit(f"上传期间文件被截短：{path.name!r}。请重新运行。")
                    response = drive.request(
                        "PUT", entry["session"], block,
                        {"Content-Type": "application/octet-stream",
                         "Content-Range": f"bytes {offset}-{offset + len(block) - 1}/{total}"},
                        allowed=(308, 404, 410), retry=False,
                    )
                    if response.transient() or response.status in (404, 410):
                        if response.status in (404, 410):
                            clear_session(entry)
                            state.save()
                        drive.backoff(failures)
                        failures += 1
                        break
                    confirmed = total if response.status in (200, 201) else offset_of(response)
                    progress.measured += max(0, confirmed - offset)
                    progress.done = base + confirmed
                    progress.show(path.name)
                    failures = 0
                    offset = confirmed
                    if response.status in (200, 201):
                        complete = True
                        break

    remote = drive.get(entry["id"])
    if signature(path) != entry["signature"] or not matches(remote, entry):
        clear_session(entry)
        state.save()
        sys.exit(f"上传后大小或 MD5 校验失败：{path.name!r}。已保留状态，请重新运行。")
    clear_session(entry)
    state.save()
    progress.files += 1
    progress.show(path.name, force=True)


def sync(source, destination, state, oauth_config=None):
    progress = Progress("准备", 0, 0)
    token = None
    if oauth_config is None:
        token = os.environ.get("GOOGLE_DRIVE_ACCESS_TOKEN") or getpass.getpass("Google access_token（输入隐藏）：").strip()
    drive = Drive(token, progress, oauth_config)
    identity = drive.identity()
    drive.account = identity["user"]["permissionId"]
    if state.data.get("account", drive.account) != drive.account:
        sys.exit("当前令牌账号与此目录的历史同步账号不同，已停止。")
    state.data["account"] = drive.account
    progress.note(f"账号：{identity['user']['displayName']}；目标：My Drive{destination}")
    paths = inventory(source, state)
    if not paths:
        progress.note("本地目录为空，无需同步。")
        return

    parent = drive.folder(destination)
    if state.data.get("folder") != parent:
        for entry in state.data["files"].values():
            entry.pop("id", None)
            clear_session(entry)
    state.data["folder"] = parent
    state.save()
    remote_files = {}
    for remote in drive.list(f"'{parent}' in parents and trashed = false"):
        remote_files.setdefault(remote["name"], []).append(remote)

    pending = []
    skipped = 0
    for path in paths:
        entry = state.data["files"][path.name]
        candidates = remote_files.get(path.name, [])
        if len(candidates) > 1:
            sys.exit(f"Drive 目标内有多个同名文件：{path.name!r}，请处理后重试。")
        remote = candidates[0] if candidates else None
        if remote and (remote["mimeType"].startswith("application/vnd.google-apps.") or "md5Checksum" not in remote):
            sys.exit(f"Drive 中存在同名的非普通文件：{path.name!r}，请处理后重试。")
        if remote and entry.get("id") != remote["id"]:
            entry["id"] = remote["id"]
            clear_session(entry)
        if matches(remote, entry):
            clear_session(entry)
            skipped += 1
        else:
            if not remote and "id" in entry and drive.get(entry["id"]) is not None:
                entry.pop("id")
                clear_session(entry)
            pending.append((path, entry, remote is not None))
    state.save()
    total = sum(entry["signature"][0] for _, entry, _ in pending)
    progress.note(f"共 {len(paths)} 个文件；内容相同跳过 {skipped} 个；待上传 {len(pending)} 个，{size_text(total)}。")
    if not pending:
        progress.note("同步完成，所有文件内容一致。")
        return

    progress = Progress("上传", total, len(pending))
    drive.progress = progress
    progress.show(force=True)
    for path, entry, existing in pending:
        upload(drive, path, entry, parent, state, progress, existing)
    progress.newline()
    progress.note(f"同步完成：上传 {len(pending)} 个，跳过 {skipped} 个，全部通过大小及 MD5 校验。")


def main():
    parser = argparse.ArgumentParser(description="将本地平铺目录单向同步到 Google Drive，显示进度及预计剩余时间。")
    parser.add_argument("--local-path", required=True, type=Path, help="本地目录，只包含普通文件")
    parser.add_argument("--drive-path", required=True, help="相对 My Drive 根目录的目标路径，例如 /backup/trade")
    parser.add_argument("--oauth-config", type=Path, help="自动续期凭据 JSON：client_id、client_secret、refresh_token")
    args = parser.parse_args()
    source = args.local_path.absolute()
    if not source.is_dir() or source.is_symlink():
        parser.error("--local-path 必须是普通目录路径")
    source = source.resolve()
    if ":" in args.drive_path or any(p in (".", "..") for p in args.drive_path.split("/")):
        parser.error("--drive-path 使用 /backup/trade 这样的路径，不是网址、gs:// 地址或文件夹 ID")
    destination = "/" + "/".join(p for p in args.drive_path.split("/") if p)
    key = hashlib.sha256(f"{source}\n{destination}".encode()).hexdigest()[:24]
    state_dir = Path(__file__).absolute().parent / ".state"
    state_dir.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(state_dir / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("同一本地目录和 Drive 路径已有同步进程运行。")
        state = State(state_dir / f"{key}.json")
        try:
            sync(source, destination, state, args.oauth_config)
        except KeyboardInterrupt:
            print("\n已中断。重新运行同一命令可继续；已确认的分块以 Drive 返回的断点为准。", file=sys.stderr)
            return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
