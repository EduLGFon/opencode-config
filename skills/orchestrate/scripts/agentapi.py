#!/usr/bin/env python3
"""Thin client for the local OpenCode server API.

The pipeline uses real server sessions, not the `subagent` tool. This module is
the only place that knows the HTTP shapes, so tests can substitute a fake client.
Standard library only; auth and service discovery come from `opencode api`.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import time
from pathlib import Path
from typing import Any

import supervision
import tasklib


DEFAULT_TIMEOUT = 30
MAX_EVENT_LINE_BYTES = 256_000


class ApiError(RuntimeError):
    """The local server request failed or returned invalid JSON."""


def parse_model(value: str) -> dict:
    """Parse provider/model#variant into the API Model.Ref shape."""
    base, _, variant = value.partition("#")
    provider, slash, name = base.partition("/")
    if not slash:
        provider, name = "opencode", base
    model = {"id": name, "providerID": provider}
    if variant and variant != "none":
        model["variant"] = variant
    return model


def format_model(value: dict | None) -> str | None:
    """Render an API Model.Ref as provider/model#variant."""
    if not isinstance(value, dict) or not value.get("id"):
        return None
    provider = value.get("providerID") or "opencode"
    variant = value.get("variant")
    suffix = f"#{variant}" if variant else ""
    return f"{provider}/{value['id']}{suffix}"


class AgentApi:
    """Drive sessions through `opencode api`."""

    def __init__(self, timeout: int = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout

    def call(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        data: Any = None,
        timeout: int | None = ...,
    ) -> Any:
        cmd = ["opencode", "api", method, path]
        for key, value in (params or {}).items():
            cmd += ["--param", f"{key}={value}"]
        if data is not None:
            cmd += ["--data", json.dumps(data)]
        limit = self.timeout if timeout is ... else timeout
        try:
            proc = subprocess.run(
                cmd, text=True, capture_output=True, timeout=limit, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ApiError(f"opencode api {method} {path} failed: {error}") from error
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            message = detail[-1] if detail else str(proc.returncode)
            raise ApiError(f"opencode api {method} {path} failed: {message}")
        raw = proc.stdout.strip()
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ApiError(f"opencode api {method} {path} returned invalid JSON") from error
        if isinstance(payload, dict) and set(payload) == {"data"}:
            return payload["data"]
        return payload

    def create_session(
        self,
        *,
        agent: str,
        model: str,
        directory: str | Path,
        title: str,
        parent: str | None = None,
        permissions: list[dict] | None = None,
    ) -> dict:
        body: dict[str, Any] = {
            "agent": agent,
            "model": parse_model(model),
            "title": title,
            "location": {"directory": str(Path(directory).expanduser().resolve())},
        }
        if parent:
            body["parentID"] = parent
        if permissions is not None:
            body["permissions"] = permissions
        session = self.call("post", "/api/session", data=body)
        if not isinstance(session, dict) or not session.get("id"):
            raise ApiError("session create returned no id")
        return session

    def prompt(self, session: str, text: str) -> Any:
        return self.call(
            "post", f"/api/session/{session}/prompt", data={"text": text}
        )

    def wait_event(
        self,
        session: str,
        timeout: float | None = None,
        *,
        timeout_s: float | None = None,
    ) -> None:
        """Bounded legacy wait on the session.idle event stream."""
        limit = timeout if timeout is not None else timeout_s
        limit = 60.0 if limit is None else float(limit)
        cmd = [
            "opencode",
            "api",
            "get",
            "/api/event",
            "--param",
            "types=session.idle",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as error:
            raise ApiError(f"cannot open event stream: {error}") from error

        def target_idle(line: str) -> bool:
            line = line.strip()
            if not line.startswith("data: "):
                return False
            try:
                payload = json.loads(line[6:])
            except json.JSONDecodeError:
                return False
            return (
                payload.get("type") == "session.idle"
                and (payload.get("data") or {}).get("sessionID") == session
            )

        try:
            active = self.call("get", "/api/session/active")
            if not isinstance(active, dict) or session not in active:
                return
            assert proc.stdout is not None
            selector = selectors.DefaultSelector()
            selector.register(proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + max(0.0, limit)
            buffer = b""
            try:
                while True:
                    while b"\n" in buffer:
                        raw, buffer = buffer.split(b"\n", 1)
                        if target_idle(raw.decode("utf-8", "replace")):
                            return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise supervision.SessionStalled(
                            f"event stream for session {session} exceeded {limit:.0f}s",
                            session=session,
                        )
                    ready = selector.select(timeout=remaining)
                    if not ready:
                        continue
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        if buffer and target_idle(buffer.decode("utf-8", "replace")):
                            return
                        raise ApiError("event stream ended before the session went idle")
                    buffer += chunk
                    if len(buffer) > MAX_EVENT_LINE_BYTES and b"\n" not in buffer:
                        raise ApiError(
                            f"event stream line exceeded {MAX_EVENT_LINE_BYTES} bytes"
                        )
            finally:
                selector.close()
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def jobs(self) -> list[dict]:
        try:
            jobs = self.call("get", "/api/experimental/job", timeout=10)
        except ApiError:
            return []
        return jobs if isinstance(jobs, list) else []

    def cancel_session_jobs(self, session: str) -> list[str]:
        cancelled: list[str] = []
        for job in self.jobs():
            if job.get("kind") != "shell" or job.get("status") != "running":
                continue
            if job.get("sessionID") != session and job.get("childSessionID") != session:
                continue
            job_id = job.get("id")
            if not job_id:
                continue
            self.call("post", f"/api/experimental/job/{job_id}/cancel")
            cancelled.append(str(job_id))
        return cancelled

    def _session_rate_limit(self, session: str) -> str | None:
        try:
            messages = self.messages_all(session, limit=10)
        except ApiError:
            return None
        text = json.dumps(messages)
        if tasklib.RATE_RE.search(text):
            return f"rate limit evidence in session {session}: {text[-300:]}"
        return None

    def wait(
        self,
        session: str,
        *,
        soft_s: float | None = None,
        hard_s: float | None = None,
        on_progress=None,
    ) -> str:
        """Wait for idle with soft no-progress and hard wall deadlines.

        Raises supervision.SessionRateLimited or supervision.SessionStalled instead
        of blocking forever. Progress is derived from server session/message/job
        activity, not only elapsed time.
        """
        def active_fn():
            try:
                return self.call("get", "/api/session/active", timeout=10)
            except ApiError:
                return None

        return supervision.wait_for_session(
            session=session,
            active_fn=active_fn,
            info_fn=lambda: self.session(session),
            messages_fn=lambda: self.messages_all(session, limit=10),
            jobs_fn=self.jobs,
            rate_limit_probe=lambda: self._session_rate_limit(session),
            soft_s=soft_s,
            hard_s=hard_s,
            on_progress=on_progress,
        )

    def session(self, session: str) -> dict:
        info = self.call("get", f"/api/session/{session}")
        if not isinstance(info, dict):
            raise ApiError(f"session {session} returned no info")
        return info

    def messages_all(self, session: str, limit: int = 20) -> list[dict]:
        data = self.call(
            "get",
            f"/api/session/{session}/message",
            params={"limit": str(limit), "order": "desc"},
        )
        if isinstance(data, dict):
            data = data.get("data") or []
        return data if isinstance(data, list) else []

    def failure(self, session: str) -> dict | None:
        """Return the session's terminal error, when it failed."""
        info = self.session(session)
        if info.get("outcome") != "failed":
            return None
        for message in self.messages_all(session):
            error = message.get("error")
            if isinstance(error, dict):
                return error
        return {"message": "session failed without an error message"}

    def messages(self, session: str, limit: int = 100) -> list[dict]:
        data = self.call(
            "get",
            f"/api/session/{session}/message",
            params={"limit": str(limit), "order": "desc", "type": "assistant"},
        )
        if isinstance(data, dict):
            data = data.get("data") or []
        return data if isinstance(data, list) else []

    def last_assistant_text(self, session: str) -> str:
        texts: list[str] = []
        for message in self.messages(session):
            if message.get("type") != "assistant":
                continue
            parts = message.get("content") or []
            text = "\n".join(
                part.get("text", "")
                for part in parts
                if isinstance(part, dict) and part.get("type") == "text"
            ).strip()
            if text:
                texts.append(text)
        for text in texts:
            if "\"role\"" in text:
                return text
        return texts[0] if texts else ""

    def usage(self, session: str) -> dict:
        info = self.session(session)
        tokens = info.get("tokens") or {}
        cache = tokens.get("cache") or {}
        return {
            "tokens_in": int(tokens.get("input") or 0),
            "tokens_out": int(tokens.get("output") or 0),
            "reasoning": int(tokens.get("reasoning") or 0),
            "cache_read": int(cache.get("read") or 0),
            "cache_write": int(cache.get("write") or 0),
            "cost_usd": float(info.get("cost") or 0.0),
            "model": format_model(info.get("model")),
        }

    def switch_model(self, session: str, model: str) -> Any:
        return self.call(
            "post",
            f"/api/session/{session}/model",
            data={"model": parse_model(model)},
        )

    def interrupt(self, session: str) -> Any:
        return self.call("post", f"/api/session/{session}/interrupt")
