"""Minimal MCPHub REST client (stdlib only).

Only the endpoints smsync needs. MCPHub's management API is what its own web UI
uses; it is not a versioned public API, so every call goes through `_call` and
fails loudly with the HTTP status and server message when something changes.
"""

from __future__ import annotations

import base64
import io
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from typing import Any

from . import __version__
from .util import SmsyncError, debug

USER_AGENT = f"smsync/{__version__}"


class HubError(SmsyncError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class VersionConflict(HubError):
    """A write raced with a newer or deleted Hub revision."""


class BinaryFile(Exception):
    """The preview endpoint withheld binary or oversized content."""


@dataclass
class Credentials:
    api_key: str | None = None
    username: str | None = None
    password: str | None = None

    def usable(self) -> bool:
        return bool(self.api_key or (self.username and self.password))


def publication_payload(skill: dict, **overrides: Any) -> dict:
    """Full PUT body for /api/skills/:id (partial bodies are rejected with 400)."""
    body = {
        "global": bool(skill.get("global")),
        "groupIds": list(skill.get("groupIds") or []),
        "visibility": skill.get("visibility") or "private",
        "sharedWithUsers": list(skill.get("sharedWithUsers") or []),
        "sharedWithUserGroups": list(skill.get("sharedWithUserGroups") or []),
        "enabled": bool(skill.get("enabled")),
    }
    body.update(overrides)
    return body


def file_digests(skill: dict) -> dict[str, str]:
    return {f["path"]: f["digest"].split(":", 1)[-1] for f in skill.get("files") or []}


def build_zip(name: str, files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(files):
            z.writestr(f"{name}/{rel}", files[rel])
    return buf.getvalue()


class Hub:
    """Talks to one MCPHub instance."""

    def __init__(self, url: str, creds: Credentials, insecure: bool = False, timeout: int = 60):
        if not url:
            raise SmsyncError("hub_url is not configured (run `smsync init`)")
        self.url = url.rstrip("/")
        self.creds = creds
        self.timeout = timeout
        self.ctx = ssl.create_default_context()
        if insecure:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE
        self._jwt: str | None = None
        self._jwt_at = 0.0

    # ------------------------------------------------------------ transport
    def _raw(
        self, method: str, path: str, body: bytes | None = None, headers: dict | None = None, auth: bool = True
    ) -> tuple[int, Any]:
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers or {})
        if auth:
            h.update(self._auth_headers())
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=h)
        debug(method, path)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as resp:
                status, data = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, data = e.code, e.read()
        except urllib.error.URLError as e:
            raise HubError(f"cannot reach {self.url}: {e.reason}") from None
        try:
            parsed = json.loads(data) if data else None
        except ValueError:
            parsed = None
            if status < 400:
                raise HubError(
                    f"{method} {path}: expected JSON, got {data[:80]!r} (wrong hub_url or a proxy page?)", status
                ) from None
        return status, parsed

    def _auth_headers(self) -> dict:
        if self.creds.api_key:
            return {"Authorization": f"Bearer {self.creds.api_key}"}
        if not self._jwt or time.time() - self._jwt_at > 12 * 3600:
            self._jwt = self.login(self.creds.username or "", self.creds.password or "")
            self._jwt_at = time.time()
        return {"x-auth-token": self._jwt}

    def _call(
        self, method: str, path: str, json_body: Any = None, raw: bytes | None = None, content_type: str | None = None
    ) -> Any:
        if not self.creds.usable():
            raise SmsyncError("no credentials (run `smsync login`, or set SMSYNC_API_KEY)")
        body, headers = raw, {}
        if json_body is not None:
            body, content_type = json.dumps(json_body).encode(), "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        status, data = self._raw(method, path, body, headers)
        if status == 401 and not self.creds.api_key:
            self._jwt = None  # expired session: log in again once
            status, data = self._raw(method, path, body, headers)
        msg = data.get("message") if isinstance(data, dict) else None
        if status == 401:
            raise HubError(
                f"{method} {path}: unauthorized ({msg or 'check your key/password'}); "
                "management calls need a key with access type 'all'",
                status,
            )
        if status == 409 and isinstance(data, dict) and data.get("code") == "SKILL_VERSION_CONFLICT":
            operation = "restore" if path.endswith("/restore") else "upload"
            raise VersionConflict(
                f"{method} {path}: Hub content changed during {operation}; review both versions", status
            )
        if status >= 400 or (isinstance(data, dict) and data.get("success") is False):
            raise HubError(f"{method} {path} failed (HTTP {status}): {msg or data}", status)
        return data.get("data") if isinstance(data, dict) and "data" in data else data

    # ------------------------------------------------------------ auth
    def login(self, username: str, password: str) -> str:
        status, data = self._raw(
            "POST",
            "/api/auth/login",
            json.dumps({"username": username, "password": password}).encode(),
            {"Content-Type": "application/json"},
            auth=False,
        )
        if status >= 400 or not isinstance(data, dict) or not data.get("token"):
            msg = data.get("message") if isinstance(data, dict) else status
            raise HubError(f"login failed: {msg}", status)
        return data["token"]

    def public_config(self) -> dict:
        status, data = self._raw("GET", "/config", auth=False)
        if status >= 400 or not isinstance(data, dict):
            raise HubError(f"{self.url} does not look like an MCPHub instance (GET /config -> {status})")
        return data.get("data") or {}

    # ------------------------------------------------------------ skills
    def _list(self, path: str, *required: str) -> list[dict]:
        # Missing data must never be interpreted as a remote mass deletion.
        rows = self._call("GET", path)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or any(not row.get(k) for k in required) for row in rows
        ):
            raise HubError(f"GET {path}: unexpected list response; check MCPHub compatibility")
        return rows

    def import_skill(self, url: str) -> dict:
        """Import a skill from a skills.sh URL or GitHub directory URL; starts unpublished."""
        return self._call("POST", "/api/skills", {"url": url})

    def list_skills(self) -> list[dict]:
        rows = self._list("/api/skills", "id", "name")
        if any(not isinstance(s.get("groupIds"), list) or not isinstance(s.get("files"), list) for s in rows):
            raise HubError("GET /api/skills: missing groupIds or files")
        return rows

    def upload_skill(self, name: str, files: dict[str, bytes], *, expected_version: str | None = None) -> dict:
        boundary = "----smsync" + uuid.uuid4().hex
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="archive"; filename="{name}.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        if expected_version is not None:
            if not re.fullmatch(r"[0-9a-f]{64}", expected_version):
                raise HubError(f"{name}: invalid Hub content version")
            head = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="expectedVersion"\r\n\r\n{expected_version}\r\n'
            ).encode() + head
        body = head + build_zip(name, files) + f"\r\n--{boundary}--\r\n".encode()
        return self._call("POST", "/api/skills", raw=body, content_type=f"multipart/form-data; boundary={boundary}")

    def set_publication(self, skill: dict, **changes: Any) -> dict:
        return self._call("PUT", f"/api/skills/{skill['id']}", publication_payload(skill, **changes))

    def delete_skill(self, skill_id: str) -> None:
        self._call("DELETE", f"/api/skills/{skill_id}")

    def get_file(self, skill_id: str, path: str) -> bytes:
        q = urllib.parse.urlencode({"path": path})
        d = self._call("GET", f"/api/skills/{skill_id}/file?{q}") or {}
        kind = d.get("kind")
        if kind == "text" and isinstance(d.get("text"), str):
            return d["text"].encode("utf-8")
        for k in ("base64", "data", "content"):
            if isinstance(d.get(k), str):
                return base64.b64decode(d[k])
        if kind in ("binary", "too-large"):
            raise BinaryFile(path)
        raise HubError(f"unexpected file payload for {path}: keys={sorted(d)}")

    # ------------------------------------------------------------ skill revisions (MCPHub >= #1832)
    def list_revisions(self, skill_id: str) -> list[dict]:
        return self._list(f"/api/skills/{skill_id}/revisions", "revision", "version")

    def restore_revision(self, skill_id: str, revision: int, *, expected_version: str) -> dict:
        if not isinstance(expected_version, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_version):
            raise HubError("restore requires a valid current Hub content version")
        return self._call(
            "POST", f"/api/skills/{skill_id}/revisions/{int(revision)}/restore", {"expectedVersion": expected_version}
        )

    # ------------------------------------------------------------ servers
    def list_servers(self) -> list[dict]:
        return self._call("GET", "/api/servers") or []

    def get_server(self, name: str) -> dict:
        """{name, status, tools, config}; the full config for the server's owner or an admin."""
        return self._call("GET", f"/api/servers/{urllib.parse.quote(name, safe='')}") or {}

    def create_server(self, name: str, config: dict) -> dict:
        return self._call("POST", "/api/servers", {"name": name, "config": config})

    # ------------------------------------------------------------ groups
    def list_groups(self) -> list[dict]:
        return self._list("/api/groups", "id", "name")

    def create_group(
        self, name: str, description: str = "", skills_delivery: str = "off", instructions: str | None = None
    ) -> dict:
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "servers": [],
            "skillsDelivery": skills_delivery,
        }
        if instructions is not None:
            body["instructions"] = instructions
        return self._call("POST", "/api/groups", body)

    def update_group(self, group_id: str, **fields: Any) -> dict:
        return self._call("PUT", f"/api/groups/{group_id}", fields)

    def delete_group(self, group_id: str) -> None:
        self._call("DELETE", f"/api/groups/{group_id}")

    # ------------------------------------------------------------ keys
    def list_keys(self) -> list[dict]:
        return self._call("GET", "/api/auth/keys") or []

    def create_key(self, name: str, access_type: str = "all", groups: list[str] | None = None) -> dict:
        return self._call(
            "POST",
            "/api/auth/keys",
            {
                "name": name,
                "enabled": True,
                "accessType": access_type,
                "allowedGroups": groups or [],
                "allowedServers": [],
            },
        )

    def update_key(self, key: dict, **changes: Any) -> dict:
        body = {k: key.get(k) for k in ("name", "enabled", "accessType", "allowedGroups", "allowedServers")}
        body.update(changes)
        return self._call("PUT", f"/api/auth/keys/{key['id']}", body)

    def delete_key(self, key_id: str) -> None:
        self._call("DELETE", f"/api/auth/keys/{key_id}")
