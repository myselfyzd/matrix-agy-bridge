#!/usr/bin/env python3
"""Matrix <-> Antigravity CLI (agy) lightweight bridge (Python 3.11 stdlib only)."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import shlex
import shutil
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from md_render import markdown_to_html

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VALID_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
MEDIA_LINE_RE = re.compile(r"^\s*MEDIA:\s*(.+?)\s*$")
MAX_MSG_CHARS = 12000
MAX_INBOUND_BYTES = 100 * 1024 * 1024  # 100 MB
INBOUND_RETENTION_SECONDS = 7 * 24 * 3600

FIRST_TURN_PREFIX = (
    "[Matrix Bridge Context]\n"
    "You are replying to the user via a Matrix chat client (Element).\n"
    "- Keep responses concise and well-formatted in Markdown.\n"
    "- To send any local image, audio, video, or file back into the Matrix room, "
    "put a standalone line at the end of your reply:\n"
    "MEDIA:/absolute/path/to/file\n"
    "---\n"
)


def load_env_file(path: Path) -> None:
    """Load simple KEY=VALUE lines from an env file without overriding existing env."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            value = value[1:-1]
        os.environ.setdefault(key, value)


@dataclass
class Config:
    homeserver: str
    user_id: str
    password: str
    allowed_users: set[str]
    workdir: Path
    agy_bin: str
    agy_extra_args: list[str]
    agy_http_proxy: str
    agy_socks_proxy: str
    state_file: Path
    media_dir: Path
    device_name: str = "Antigravity CLI Bridge"
    sync_timeout_ms: int = 30000
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        homeserver = os.environ.get("MATRIX_HOMESERVER", "http://127.0.0.1:8008").rstrip("/")
        user_id = os.environ["MATRIX_USER_ID"].strip()
        password = os.environ["MATRIX_PASSWORD"]
        allowed_raw = os.environ.get("MATRIX_ALLOWED_USERS", "")
        allowed_users = {u.strip() for u in allowed_raw.split(",") if u.strip()}
        if not allowed_users:
            raise ValueError("MATRIX_ALLOWED_USERS must specify at least one Matrix user ID")

        default_workdir = str(Path.cwd())
        workdir = Path(os.environ.get("AGY_WORKDIR", default_workdir)).expanduser().resolve()
        default_agy = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        agy_bin = os.path.expanduser(os.environ.get("AGY_BIN", default_agy))
        extra_args_raw = os.environ.get("AGY_EXTRA_ARGS", "--dangerously-skip-permissions").strip()
        agy_extra_args = shlex.split(extra_args_raw) if extra_args_raw else []
        agy_http_proxy = os.environ.get("AGY_HTTP_PROXY", "").strip()
        agy_socks_proxy = os.environ.get("AGY_SOCKS_PROXY", "").strip()

        cache_root = Path(
            os.environ.get("BRIDGE_DATA_DIR", str(Path.home() / ".cache" / "matrix-agy-bridge"))
        ).expanduser()
        state_file = cache_root / "state.json"
        media_dir = cache_root / "inbound"

        return cls(
            homeserver=homeserver,
            user_id=user_id,
            password=password,
            allowed_users=allowed_users,
            workdir=workdir,
            agy_bin=agy_bin,
            agy_extra_args=agy_extra_args,
            agy_http_proxy=agy_http_proxy,
            agy_socks_proxy=agy_socks_proxy,
            state_file=state_file,
            media_dir=media_dir,
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )


# ---------------------------------------------------------------------------
# Persistent State
# ---------------------------------------------------------------------------


class StateStore:
    """Atomic JSON persistence for auth token, sync cursor, and per-room sessions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "access_token": None,
            "device_id": None,
            "next_batch": None,
            "rooms": {},
        }
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                self.data.setdefault("rooms", {})
        except Exception as exc:
            logging.warning("Failed to load state file %s: %s", self.path, exc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def room(self, room_id: str) -> dict[str, Any]:
        rooms = self.data.setdefault("rooms", {})
        entry = rooms.get(room_id)
        if not isinstance(entry, dict):
            entry = {
                "conversation_id": None,
                "model": None,
                "effort": None,
                "encrypted_warned": False,
            }
            rooms[room_id] = entry
        return entry


# ---------------------------------------------------------------------------
# Minimal Matrix Client (stdlib urllib, explicit no-proxy for local Synapse)
# ---------------------------------------------------------------------------


class MatrixError(Exception):
    def __init__(self, status: int, errcode: str, message: str) -> None:
        super().__init__(f"HTTP {status} ({errcode}): {message}")
        self.status = status
        self.errcode = errcode
        self.error_message = message


class MatrixClient:
    def __init__(self, cfg: Config, state: StateStore) -> None:
        self.cfg = cfg
        self.state = state
        # Explicitly disable proxies so local homeserver requests never route through external proxies
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def access_token(self) -> str | None:
        return self.state.data.get("access_token")

    def _request_sync(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        auth: bool = True,
        timeout: float = 45.0,
    ) -> tuple[int, bytes, dict[str, str]]:
        url = f"{self.cfg.homeserver}{path}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"

        headers: dict[str, str] = {"User-Agent": "matrix-agy-bridge/1.0"}
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            data = raw_body
            if content_type:
                headers["Content-Type"] = content_type

        if auth and self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            body = exc.read()
            errcode = "HTTP_ERROR"
            msg = body.decode("utf-8", errors="replace")[:300]
            try:
                payload = json.loads(body)
                errcode = str(payload.get("errcode", errcode))
                msg = str(payload.get("error", msg))
            except Exception:
                pass
            raise MatrixError(exc.code, errcode, msg) from exc

    async def api_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        auth: bool = True,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        _, body, _ = await asyncio.to_thread(
            self._request_sync,
            method,
            path,
            params=params,
            json_body=json_body,
            raw_body=raw_body,
            content_type=content_type,
            auth=auth,
            timeout=timeout,
        )
        if not body:
            return {}
        return json.loads(body.decode("utf-8"))

    async def ensure_logged_in(self) -> None:
        if self.access_token:
            try:
                who = await self.api_json("GET", "/_matrix/client/v3/account/whoami", timeout=10)
                if who.get("user_id") == self.cfg.user_id:
                    logging.info(
                        "Authenticated via saved token as %s (device=%s)",
                        self.cfg.user_id,
                        who.get("device_id") or self.state.data.get("device_id"),
                    )
                    return
            except MatrixError as exc:
                logging.warning("Saved Matrix token rejected (%s); logging in again", exc)
            except Exception as exc:
                logging.warning("whoami failed (%s); will try fresh login", exc)

        localpart = self.cfg.user_id.lstrip("@").split(":", 1)[0]
        payload: dict[str, Any] = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": localpart},
            "password": self.cfg.password,
            "initial_device_display_name": self.cfg.device_name,
        }
        if self.state.data.get("device_id"):
            payload["device_id"] = self.state.data["device_id"]

        resp = await self.api_json(
            "POST", "/_matrix/client/v3/login", json_body=payload, auth=False, timeout=15
        )
        self.state.data["access_token"] = resp["access_token"]
        self.state.data["device_id"] = resp.get("device_id")
        self.state.save()
        logging.info(
            "Logged in as %s (device=%s)",
            resp.get("user_id"),
            resp.get("device_id"),
        )

    async def sync(self, since: str | None, timeout_ms: int) -> dict[str, Any]:
        params: dict[str, Any] = {"timeout": timeout_ms}
        if since:
            params["since"] = since
        http_timeout = max(15.0, (timeout_ms / 1000.0) + 25.0)
        return await self.api_json(
            "GET", "/_matrix/client/v3/sync", params=params, timeout=http_timeout
        )

    async def join_room(self, room_id: str) -> None:
        encoded = urllib.parse.quote(room_id, safe="")
        await self.api_json("POST", f"/_matrix/client/v3/join/{encoded}", json_body={}, timeout=15)

    async def set_typing(self, room_id: str, typing: bool, timeout_ms: int = 30000) -> None:
        r_enc = urllib.parse.quote(room_id, safe="")
        u_enc = urllib.parse.quote(self.cfg.user_id, safe="")
        body: dict[str, Any] = {"typing": typing}
        if typing:
            body["timeout"] = timeout_ms
        try:
            await self.api_json(
                "PUT",
                f"/_matrix/client/v3/rooms/{r_enc}/typing/{u_enc}",
                json_body=body,
                timeout=10,
            )
        except Exception as exc:
            logging.debug("set_typing(%s) failed: %s", typing, exc)

    async def send_markdown(self, room_id: str, text: str) -> None:
        chunks = split_long_text(text, MAX_MSG_CHARS)
        r_enc = urllib.parse.quote(room_id, safe="")
        for chunk in chunks:
            txn_id = uuid.uuid4().hex
            content: dict[str, Any] = {
                "msgtype": "m.text",
                "body": chunk,
                "format": "org.matrix.custom.html",
                "formatted_body": markdown_to_html(chunk),
            }
            await self.api_json(
                "PUT",
                f"/_matrix/client/v3/rooms/{r_enc}/send/m.room.message/{txn_id}",
                json_body=content,
                timeout=20,
            )

    async def send_file(self, room_id: str, file_path: Path) -> None:
        if not file_path.is_file():
            raise FileNotFoundError(str(file_path))

        data = await asyncio.to_thread(file_path.read_bytes)
        mime, _ = mimetypes.guess_type(str(file_path))
        if not mime:
            mime = "application/octet-stream"

        filename = file_path.name
        upload_resp = await self.api_json(
            "POST",
            "/_matrix/media/v3/upload",
            params={"filename": filename},
            raw_body=data,
            content_type=mime,
            timeout=120,
        )
        mxc_uri = upload_resp["content_uri"]

        if mime.startswith("image/"):
            msgtype = "m.image"
        elif mime.startswith("video/"):
            msgtype = "m.video"
        elif mime.startswith("audio/"):
            msgtype = "m.audio"
        else:
            msgtype = "m.file"

        r_enc = urllib.parse.quote(room_id, safe="")
        txn_id = uuid.uuid4().hex
        content: dict[str, Any] = {
            "msgtype": msgtype,
            "body": filename,
            "url": mxc_uri,
            "info": {
                "mimetype": mime,
                "size": len(data),
            },
        }
        await self.api_json(
            "PUT",
            f"/_matrix/client/v3/rooms/{r_enc}/send/m.room.message/{txn_id}",
            json_body=content,
            timeout=30,
        )

    async def download_mxc(
        self, mxc_url: str, suggested_name: str, mimetype: str | None
    ) -> Path:
        if not mxc_url.startswith("mxc://"):
            raise ValueError(f"Unsupported media URL: {mxc_url}")
        rest = mxc_url[len("mxc://") :]
        if "/" not in rest:
            raise ValueError(f"Invalid mxc URL: {mxc_url}")
        server_name, media_id = rest.split("/", 1)
        s_enc = urllib.parse.quote(server_name, safe="")
        m_enc = urllib.parse.quote(media_id, safe="")

        endpoints = [
            f"/_matrix/client/v1/media/download/{s_enc}/{m_enc}",
            f"/_matrix/media/v3/download/{s_enc}/{m_enc}",
        ]

        self.cfg.media_dir.mkdir(parents=True, exist_ok=True)
        cleanup_old_files(self.cfg.media_dir, INBOUND_RETENTION_SECONDS)

        safe_name = sanitize_filename(suggested_name or "attachment")
        if "." not in safe_name and mimetype:
            ext = mimetypes.guess_extension(mimetype.split(";")[0].strip())
            if ext:
                if ext == ".jpe":
                    ext = ".jpg"
                safe_name += ext
        dest = self.cfg.media_dir / f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{safe_name}"

        def _download_sync() -> Path:
            last_err: Exception | None = None
            for ep in endpoints:
                url = f"{self.cfg.homeserver}{ep}"
                headers = {
                    "User-Agent": "matrix-agy-bridge/1.0",
                    "Authorization": f"Bearer {self.access_token}",
                }
                req = urllib.request.Request(url, headers=headers, method="GET")
                try:
                    with self._opener.open(req, timeout=60) as resp:
                        total = 0
                        with dest.open("wb") as fp:
                            while True:
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                total += len(chunk)
                                if total > MAX_INBOUND_BYTES:
                                    raise ValueError("Attachment exceeds 100MB limit")
                                fp.write(chunk)
                        return dest
                except urllib.error.HTTPError as exc:
                    last_err = exc
                    if exc.code == 404:
                        continue
                    raise
                except Exception as exc:
                    last_err = exc
                    raise
            if dest.exists():
                dest.unlink(missing_ok=True)
            raise RuntimeError(f"Failed to download {mxc_url}: {last_err}")

        return await asyncio.to_thread(_download_sync)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sanitize_filename(name: str) -> str:
    base = Path(name).name
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("._")
    return cleaned[:100] or "file"


def cleanup_old_files(directory: Path, max_age_seconds: int) -> None:
    now = time.time()
    try:
        for entry in directory.iterdir():
            if entry.is_file() and (now - entry.stat().st_mtime) > max_age_seconds:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def split_long_text(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def extract_media_paths(reply_text: str) -> tuple[str, list[Path]]:
    """Split MEDIA:/path lines out of an agy reply."""
    kept_lines: list[str] = []
    media_paths: list[Path] = []
    for line in reply_text.splitlines():
        m = MEDIA_LINE_RE.match(line)
        if m:
            raw_path = m.group(1).strip().strip("\"'`")
            if raw_path.startswith("/"):
                media_paths.append(Path(raw_path))
                continue
        kept_lines.append(line)
    cleaned_text = "\n".join(kept_lines).strip()
    return cleaned_text, media_paths


def parse_agy_json(stdout_text: str) -> dict[str, Any] | None:
    text = stdout_text.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: try last non-empty line
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def format_duration(seconds: float) -> str:
    secs = int(seconds)
    if secs < 60:
        return f"{secs}s"
    mins, secs = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins}m"


# ---------------------------------------------------------------------------
# Per-Room Worker & Bridge Coordinator
# ---------------------------------------------------------------------------


@dataclass
class PendingTask:
    prompt: str
    sender: str
    event_id: str


@dataclass
class RoomWorker:
    room_id: str
    queue: asyncio.Queue[PendingTask] = field(default_factory=asyncio.Queue)
    worker_task: asyncio.Task[None] | None = None
    current_proc: asyncio.subprocess.Process | None = None
    running_since: float | None = None
    cancelled_current: bool = False


class AgyMatrixBridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = StateStore(cfg.state_file)
        self.mx = MatrixClient(cfg, self.state)
        self.workers: dict[str, RoomWorker] = {}
        self.seen_events: deque[str] = deque(maxlen=2000)
        self.seen_set: set[str] = set()
        self.started_at = time.time()
        self.stop_event = asyncio.Event()

    def _mark_seen(self, event_id: str) -> bool:
        """Return True if already seen, else record and return False."""
        if not event_id:
            return False
        if event_id in self.seen_set:
            return True
        if len(self.seen_events) == self.seen_events.maxlen:
            old = self.seen_events.popleft()
            self.seen_set.discard(old)
        self.seen_events.append(event_id)
        self.seen_set.add(event_id)
        return False

    def _agy_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.cfg.agy_http_proxy:
            env["http_proxy"] = self.cfg.agy_http_proxy
            env["https_proxy"] = self.cfg.agy_http_proxy
            env["HTTP_PROXY"] = self.cfg.agy_http_proxy
            env["HTTPS_PROXY"] = self.cfg.agy_http_proxy
        if self.cfg.agy_socks_proxy:
            env["all_proxy"] = self.cfg.agy_socks_proxy
            env["ALL_PROXY"] = self.cfg.agy_socks_proxy
        env.setdefault("NO_PROXY", "127.0.0.1,localhost")
        env.setdefault("no_proxy", "127.0.0.1,localhost")
        local_bin = str(Path.home() / ".local" / "bin")
        if local_bin not in env.get("PATH", "").split(":"):
            env["PATH"] = f"{local_bin}:{env.get('PATH', '')}"
        return env

    def _get_worker(self, room_id: str) -> RoomWorker:
        worker = self.workers.get(room_id)
        if worker is None:
            worker = RoomWorker(room_id=room_id)
            worker.worker_task = asyncio.create_task(self._room_loop(worker))
            self.workers[room_id] = worker
        return worker

    async def _terminate_proc(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def _typing_keeper(self, room_id: str, stop_flag: asyncio.Event) -> None:
        try:
            while not stop_flag.is_set():
                await self.mx.set_typing(room_id, True, timeout_ms=30000)
                try:
                    await asyncio.wait_for(stop_flag.wait(), timeout=20.0)
                except asyncio.TimeoutError:
                    continue
        finally:
            await self.mx.set_typing(room_id, False)

    async def _room_loop(self, worker: RoomWorker) -> None:
        room_id = worker.room_id
        while not self.stop_event.is_set():
            task = await worker.queue.get()
            typing_stop = asyncio.Event()
            typing_task = asyncio.create_task(self._typing_keeper(room_id, typing_stop))
            worker.running_since = time.time()
            worker.cancelled_current = False
            try:
                await self._execute_agy_turn(worker, task)
            except Exception as exc:
                logging.exception("Unhandled error executing task in %s", room_id)
                try:
                    await self.mx.send_markdown(room_id, f"执行出错：`{exc}`")
                except Exception:
                    pass
            finally:
                worker.current_proc = None
                worker.running_since = None
                typing_stop.set()
                try:
                    await typing_task
                except Exception:
                    pass
                worker.queue.task_done()

    async def _execute_agy_turn(self, worker: RoomWorker, task: PendingTask) -> None:
        room_id = worker.room_id
        rstate = self.state.room(room_id)
        conv_id: str | None = rstate.get("conversation_id")
        model: str | None = rstate.get("model")
        effort: str | None = rstate.get("effort")

        prompt = task.prompt
        if not conv_id:
            prompt = FIRST_TURN_PREFIX + prompt

        cmd: list[str] = [
            self.cfg.agy_bin,
            "--output-format",
            "json",
            "--disable-slash-commands",
            *self.cfg.agy_extra_args,
        ]
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        cmd.extend(["-p", prompt])

        logging.info(
            "Running agy in %s (conv=%s, model=%s, effort=%s, prompt_len=%d)",
            room_id,
            conv_id or "NEW",
            model or "default",
            effort or "default",
            len(prompt),
        )

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.cfg.workdir),
            env=self._agy_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        worker.current_proc = proc
        stdout_b, stderr_b = await proc.communicate()

        if worker.cancelled_current:
            logging.info("Task in %s was cancelled by user", room_id)
            return

        stdout_s = stdout_b.decode("utf-8", errors="replace")
        stderr_s = stderr_b.decode("utf-8", errors="replace").strip()

        parsed = parse_agy_json(stdout_s)
        if parsed and parsed.get("conversation_id"):
            rstate["conversation_id"] = parsed["conversation_id"]
            self.state.save()

        if proc.returncode != 0:
            err_detail = ""
            if parsed and parsed.get("response"):
                err_detail = str(parsed["response"]).strip()
            elif stderr_s:
                err_detail = stderr_s[-1200:]
            elif stdout_s.strip():
                err_detail = stdout_s.strip()[-1200:]
            else:
                err_detail = f"exit code {proc.returncode}"

            hint = ""
            if conv_id:
                hint = "\n\n（如果提示旧会话异常，发 `/new` 开启新对话再试）"
            await self.mx.send_markdown(
                room_id,
                f"**agy 执行失败（退出码 {proc.returncode}）**\n```\n{err_detail}\n```{hint}",
            )
            return

        reply_text = ""
        if parsed is not None:
            reply_text = str(parsed.get("response") or "").strip()
        else:
            reply_text = stdout_s.strip()

        clean_text, media_paths = extract_media_paths(reply_text)
        if clean_text:
            await self.mx.send_markdown(room_id, clean_text)
        elif not media_paths:
            await self.mx.send_markdown(room_id, "（已完成，无文本输出）")

        failed_media: list[str] = []
        for path in media_paths:
            if not path.is_file():
                failed_media.append(f"{path}（文件不存在）")
                continue
            try:
                await self.mx.send_file(room_id, path)
            except Exception as exc:
                logging.warning("Failed to upload media %s: %s", path, exc)
                failed_media.append(f"{path}（上传失败：{exc}）")

        if failed_media:
            await self.mx.send_markdown(
                room_id,
                "部分附件未能发送：\n" + "\n".join(f"- `{item}`" for item in failed_media),
            )

    # -----------------------------------------------------------------------
    # Slash commands (handled immediately, bypassing queue)
    # -----------------------------------------------------------------------

    async def _handle_command(self, room_id: str, text: str) -> bool:
        stripped = text.strip()
        if not stripped.startswith("/"):
            return False

        parts = stripped.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/help", "/start"):
            await self.mx.send_markdown(
                room_id,
                "**Antigravity Matrix 桥接命令**\n"
                "- `/new`（或 `/reset`）：清空当前房间上下文，开启新对话\n"
                "- `/model [模型ID | default | list]`：查看、切换、重置或列出可用模型\n"
                "- `/effort [none|low|medium|high|xhigh|max|default]`：查看或切换思考深度\n"
                "- `/cancel`（或 `/stop`）：立即中止当前任务并清空排队消息\n"
                "- `/status`：查看当前对话 ID、模型、运行状态与队列\n"
                "- `/send <绝对路径>`：直接发送本机指定文件/图片到本房间\n"
                "- `/help`：显示此帮助",
            )
            return True

        if cmd in ("/new", "/reset"):
            worker = self.workers.get(room_id)
            if worker and worker.current_proc and worker.current_proc.returncode is None:
                await self.mx.send_markdown(
                    room_id, "当前仍有任务在执行，请先发 `/cancel` 中止后再 `/new`。"
                )
                return True
            rstate = self.state.room(room_id)
            old_conv = rstate.get("conversation_id")
            rstate["conversation_id"] = None
            self.state.save()
            msg = "已开启新对话（上下文已重置）。"
            if old_conv:
                msg += f"\n旧对话 ID：`{old_conv}`"
            await self.mx.send_markdown(room_id, msg)
            return True

        if cmd in ("/cancel", "/stop"):
            worker = self.workers.get(room_id)
            dropped = 0
            stopped_running = False
            if worker:
                while not worker.queue.empty():
                    try:
                        worker.queue.get_nowait()
                        worker.queue.task_done()
                        dropped += 1
                    except asyncio.QueueEmpty:
                        break
                if worker.current_proc and worker.current_proc.returncode is None:
                    worker.cancelled_current = True
                    await self._terminate_proc(worker.current_proc)
                    stopped_running = True
            if stopped_running or dropped:
                details = []
                if stopped_running:
                    details.append("已中止正在执行的任务")
                if dropped:
                    details.append(f"已清空 {dropped} 条排队消息")
                await self.mx.send_markdown(room_id, "，".join(details) + "。")
            else:
                await self.mx.send_markdown(room_id, "当前没有正在执行或排队的任务。")
            return True

        if cmd == "/model":
            rstate = self.state.room(room_id)
            if not arg:
                cur = rstate.get("model") or "（继承 agy 默认设置）"
                await self.mx.send_markdown(
                    room_id,
                    f"当前模型：`{cur}`\n用法：`/model <模型ID>`、`/model default`、`/model list`",
                )
                return True
            if arg.lower() == "list":
                await self._reply_model_list(room_id)
                return True
            if arg.lower() in ("default", "reset", "none"):
                rstate["model"] = None
                self.state.save()
                await self.mx.send_markdown(room_id, "已恢复为继承 `agy` 默认模型设置。")
                return True
            rstate["model"] = arg
            self.state.save()
            await self.mx.send_markdown(room_id, f"本房间模型已切换为：`{arg}`（下一条消息生效）。")
            return True

        if cmd == "/effort":
            rstate = self.state.room(room_id)
            if not arg:
                cur = rstate.get("effort") or "（继承 agy 默认设置）"
                await self.mx.send_markdown(
                    room_id,
                    f"当前思考深度：`{cur}`\n可选：`{' | '.join(VALID_EFFORTS)} | default`",
                )
                return True
            val = arg.lower()
            if val in ("default", "reset"):
                rstate["effort"] = None
                self.state.save()
                await self.mx.send_markdown(room_id, "已恢复为继承 `agy` 默认思考深度。")
                return True
            if val not in VALID_EFFORTS:
                await self.mx.send_markdown(
                    room_id, f"无效值 `{arg}`，可选：`{' | '.join(VALID_EFFORTS)} | default`"
                )
                return True
            rstate["effort"] = val
            self.state.save()
            await self.mx.send_markdown(room_id, f"本房间思考深度已设为：`{val}`（下一条消息生效）。")
            return True

        if cmd == "/status":
            rstate = self.state.room(room_id)
            worker = self.workers.get(room_id)
            running = bool(worker and worker.running_since is not None)
            qsize = worker.queue.qsize() if worker else 0
            run_desc = (
                f"执行中（已耗时 {format_duration(time.time() - worker.running_since)}）"
                if running and worker and worker.running_since
                else "空闲"
            )
            await self.mx.send_markdown(
                room_id,
                f"**@agy 状态**\n"
                f"- 运行状态：{run_desc}\n"
                f"- 排队消息：{qsize}\n"
                f"- 对话 ID：`{rstate.get('conversation_id') or '未开始'}`\n"
                f"- 模型：`{rstate.get('model') or '默认'}`\n"
                f"- 思考深度：`{rstate.get('effort') or '默认'}`\n"
                f"- 默认工作区：`{self.cfg.workdir}`\n"
                f"- 桥接运行时长：{format_duration(time.time() - self.started_at)}",
            )
            return True

        if cmd == "/send":
            if not arg:
                await self.mx.send_markdown(room_id, "用法：`/send /绝对路径/文件名`")
                return True
            target = Path(arg.strip().strip("\"'")).expanduser()
            if not target.is_file():
                await self.mx.send_markdown(room_id, f"找不到文件：`{target}`")
                return True
            try:
                await self.mx.send_file(room_id, target)
            except Exception as exc:
                await self.mx.send_markdown(room_id, f"发送失败：`{exc}`")
            return True

        return False

    async def _reply_model_list(self, room_id: str) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.cfg.agy_bin,
                "models",
                cwd=str(self.cfg.workdir),
                env=self._agy_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=25)
            out = stdout_b.decode("utf-8", errors="replace")
            # Strip ANSI spinner/control sequences
            out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)
            lines = [
                ln.strip()
                for ln in out.splitlines()
                if ln.strip() and "Fetching available models" not in ln
            ]
            if lines:
                await self.mx.send_markdown(
                    room_id,
                    "**可用模型列表**\n```\n" + "\n".join(lines) + "\n```\n发送 `/model <左侧ID>` 即可切换。",
                )
            else:
                err = stderr_b.decode("utf-8", errors="replace").strip()
                await self.mx.send_markdown(room_id, f"获取模型列表为空。\n`{err[:400]}`")
        except Exception as exc:
            await self.mx.send_markdown(room_id, f"获取模型列表失败：`{exc}`")

    # -----------------------------------------------------------------------
    # Sync event handlers
    # -----------------------------------------------------------------------

    async def _handle_invite(self, room_id: str, invite_data: dict[str, Any]) -> None:
        inviter: str | None = None
        events = invite_data.get("invite_state", {}).get("events", [])
        for ev in events:
            if (
                ev.get("type") == "m.room.member"
                and ev.get("state_key") == self.cfg.user_id
                and ev.get("content", {}).get("membership") == "invite"
            ):
                inviter = ev.get("sender")
                break
        if inviter not in self.cfg.allowed_users:
            logging.info("Ignoring invite to %s from unauthorized user %s", room_id, inviter)
            return
        logging.info("Accepting invite to %s from %s", room_id, inviter)
        try:
            await self.mx.join_room(room_id)
            await self.mx.send_markdown(
                room_id,
                "你好！我是 **Antigravity (`agy`)**，直接发消息或图片即可。\n"
                "发 `/help` 查看 `/new` `/model` `/effort` `/cancel` `/status` 等命令。",
            )
        except Exception as exc:
            logging.error("Failed to join invited room %s: %s", room_id, exc)

    async def _handle_timeline_event(self, room_id: str, ev: dict[str, Any]) -> None:
        event_id = str(ev.get("event_id") or "")
        if self._mark_seen(event_id):
            return

        sender = ev.get("sender")
        if sender == self.cfg.user_id or sender not in self.cfg.allowed_users:
            return

        ev_type = ev.get("type")
        if ev_type == "m.room.encrypted":
            rstate = self.state.room(room_id)
            if not rstate.get("encrypted_warned"):
                rstate["encrypted_warned"] = True
                self.state.save()
                await self.mx.send_markdown(
                    room_id,
                    "本房间开启了端到端加密（E2EE），`@agy` 桥接未启用加密，无法读取密文消息。"
                    "请新建一个**未加密**私聊房间邀请我。",
                )
            return

        if ev_type != "m.room.message":
            return

        content = ev.get("content") or {}
        msgtype = content.get("msgtype")
        body = str(content.get("body") or "").strip()

        if msgtype in ("m.text", "m.notice", "m.emote"):
            if not body:
                return
            if await self._handle_command(room_id, body):
                return
            worker = self._get_worker(room_id)
            await worker.queue.put(PendingTask(prompt=body, sender=sender, event_id=event_id))
            return

        if msgtype in ("m.image", "m.file", "m.audio", "m.video"):
            mxc_url = content.get("url")
            if not mxc_url:
                return
            info = content.get("info") or {}
            mimetype = info.get("mimetype")
            filename = content.get("filename") or body or "attachment"
            try:
                local_path = await self.mx.download_mxc(mxc_url, filename, mimetype)
            except Exception as exc:
                logging.error("Failed downloading media %s: %s", mxc_url, exc)
                await self.mx.send_markdown(room_id, f"下载附件失败：`{exc}`")
                return

            kind_map = {
                "m.image": "图片",
                "m.file": "文件",
                "m.audio": "音频",
                "m.video": "视频",
            }
            kind = kind_map.get(msgtype, "附件")
            caption = body if (body and body != filename) else ""
            prompt_lines = [
                f"[用户通过 Matrix 发送了{kind}]",
                f"本地路径: {local_path}",
                f"原始文件名: {filename}",
            ]
            if mimetype:
                prompt_lines.append(f"MIME 类型: {mimetype}")
            if caption:
                prompt_lines.append(f"附言: {caption}")
            else:
                prompt_lines.append("请查看并处理该附件（如果是图片可直接用 read_file 查看）。")

            worker = self._get_worker(room_id)
            await worker.queue.put(
                PendingTask(prompt="\n".join(prompt_lines), sender=sender, event_id=event_id)
            )

    async def run(self) -> None:
        await self.mx.ensure_logged_in()

        # First sync if no cursor exists: capture next_batch without replaying old timeline
        if not self.state.data.get("next_batch"):
            logging.info("Initial sync (timeout=0) to establish sync cursor without replaying history")
            initial = await self.mx.sync(since=None, timeout_ms=0)
            self.state.data["next_batch"] = initial.get("next_batch")
            self.state.save()
            for room_id, invite_data in (
                initial.get("rooms", {}).get("invite", {}).items()
            ):
                await self._handle_invite(room_id, invite_data)

        backoff = 1.0
        logging.info(
            "Bridge ready: bot=%s allowed=%s workdir=%s",
            self.cfg.user_id,
            ",".join(sorted(self.cfg.allowed_users)),
            self.cfg.workdir,
        )

        while not self.stop_event.is_set():
            try:
                resp = await self.mx.sync(
                    since=self.state.data.get("next_batch"),
                    timeout_ms=self.cfg.sync_timeout_ms,
                )
                backoff = 1.0

                next_batch = resp.get("next_batch")
                if next_batch and next_batch != self.state.data.get("next_batch"):
                    self.state.data["next_batch"] = next_batch
                    self.state.save()

                rooms = resp.get("rooms") or {}
                for room_id, invite_data in (rooms.get("invite") or {}).items():
                    await self._handle_invite(room_id, invite_data)

                for room_id, join_data in (rooms.get("join") or {}).items():
                    events = (join_data.get("timeline") or {}).get("events") or []
                    for ev in events:
                        await self._handle_timeline_event(room_id, ev)

            except MatrixError as exc:
                if exc.status == 401 or exc.errcode == "M_UNKNOWN_TOKEN":
                    logging.warning("Token invalidated (%s); re-authenticating...", exc)
                    self.state.data["access_token"] = None
                    try:
                        await self.mx.ensure_logged_in()
                    except Exception as login_exc:
                        logging.error("Re-login failed: %s", login_exc)
                else:
                    logging.error("Matrix sync error: %s", exc)
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2.0, 30.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logging.error("Sync loop exception: %s", exc)
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2.0, 30.0)

        await self.shutdown()

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def shutdown(self) -> None:
        logging.info("Shutting down bridge...")
        for worker in self.workers.values():
            if worker.current_proc and worker.current_proc.returncode is None:
                worker.cancelled_current = True
                await self._terminate_proc(worker.current_proc)
            if worker.worker_task and not worker.worker_task.done():
                worker.worker_task.cancel()
        self.state.save()


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    env_path = Path(os.environ.get("BRIDGE_ENV_FILE", str(base_dir / "config.env")))
    load_env_file(env_path)

    cfg = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    bridge = AgyMatrixBridge(cfg)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _request_stop() -> None:
        logging.info("Received stop signal")
        bridge.stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(bridge.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
