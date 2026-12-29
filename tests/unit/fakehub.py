"""In-memory stand-in for the MCPHub API, mirroring the behaviour verified against a real hub:

* same-name upload replaces the whole file set in place and keeps id + publication
* new skills start unpublished (enabled=False, no groups)
* binary files are listed but their content is not served by the file endpoint
"""

from __future__ import annotations

import hashlib
import uuid

from smsync.hub import BinaryFile, HubError, VersionConflict, publication_payload


def _is_text(b: bytes) -> bool:
    try:
        b.decode("utf-8")
        return b"\x00" not in b
    except UnicodeDecodeError:
        return False


class FakeHub:
    def __init__(self):
        self.skills: dict[str, dict] = {}  # id -> skill meta
        self.content: dict[str, dict[str, bytes]] = {}
        self.groups: dict[str, dict] = {}
        self.servers: dict[str, dict] = {}
        self.import_sources: dict[str, tuple[str, dict[str, bytes]]] = {}
        self.calls: list[str] = []
        self.keys: dict[str, dict] = {}

    # helpers for tests ---------------------------------------------------
    def add_group(self, name: str) -> dict:
        g = {"id": "g-" + uuid.uuid4().hex[:8], "name": name, "skillsDelivery": "both", "servers": []}
        self.groups[g["id"]] = g
        return g

    def add_server(self, name: str) -> dict:
        self.servers[name] = {"name": name}
        return self.servers[name]

    def add_import(self, url: str, name: str, files: dict[str, bytes]) -> None:
        self.import_sources[url] = (name, files)

    def groups_by_name(self) -> dict:
        return {g["name"]: g for g in self.groups.values()}

    def by_name(self, name: str) -> dict | None:
        return next((s for s in self.skills.values() if s["name"] == name), None)

    def put_skill(self, name: str, files: dict[str, bytes], groups=()) -> dict:
        s = self.upload_skill(name, files)
        return self.set_publication(s, groupIds=list(groups), enabled=True)

    # API -------------------------------------------------------------------
    def list_skills(self):
        self.calls.append("list")
        return [
            dict(s, groupIds=list(s["groupIds"]), files=[dict(f) for f in s["files"]]) for s in self.skills.values()
        ]

    def upload_skill(self, name, files, *, expected_version=None):
        self.calls.append(f"upload {name}")
        s = self.by_name(name)
        if expected_version is not None and (s or {}).get("version") != expected_version:
            raise VersionConflict("Hub content changed during upload", 409)
        if s is None:
            s = {
                "id": "s-" + uuid.uuid4().hex[:8],
                "name": name,
                "owner": "me",
                "visibility": "private",
                "enabled": False,
                "global": False,
                "groupIds": [],
            }
            self.skills[s["id"]] = s
        self.content[s["id"]] = dict(files)
        s["files"] = [
            {"path": p, "digest": "sha256:" + hashlib.sha256(b).hexdigest(), "size": len(b)}
            for p, b in sorted(files.items())
        ]
        s["version"] = hashlib.sha256(repr(sorted(s["files"], key=lambda f: f["path"])).encode()).hexdigest()
        return dict(s, groupIds=list(s["groupIds"]))

    def import_skill(self, url):
        self.calls.append(f"import {url}")
        if url not in self.import_sources:
            raise HubError(f"no fake import source for {url}", 400)
        name, files = self.import_sources[url]
        return self.upload_skill(name, files)

    def set_publication(self, skill, **changes):
        self.calls.append(f"publish {skill['name']}")
        body = publication_payload(skill, **changes)
        s = self.skills[skill["id"]]
        s.update(groupIds=list(body["groupIds"]), enabled=body["enabled"], **{"global": body["global"]})
        return dict(s, groupIds=list(s["groupIds"]))

    def delete_skill(self, sid):
        self.calls.append(f"delete {self.skills[sid]['name']}")
        del self.skills[sid]
        del self.content[sid]

    def get_file(self, sid, path):
        if sid not in self.content or path not in self.content[sid]:
            raise HubError("not found", 404)
        b = self.content[sid][path]
        if len(b) > 512 * 1024 or not _is_text(b):
            raise BinaryFile(path)
        return b

    def list_keys(self):
        return [dict(k) for k in self.keys.values()]

    def create_key(self, name, access_type="all", groups=None):
        k = {
            "id": "k-" + uuid.uuid4().hex[:8],
            "name": name,
            "enabled": True,
            "accessType": access_type,
            "allowedGroups": list(groups or []),
            "allowedServers": [],
            "token": "tok-" + uuid.uuid4().hex,
        }
        self.keys[k["id"]] = k
        return dict(k)

    def update_key(self, key, **changes):
        self.calls.append(f"key {key['name']}")
        self.keys[key["id"]].update(changes)
        return dict(self.keys[key["id"]])

    def list_servers(self):
        self.calls.append("servers")
        return [dict(s) for s in self.servers.values()]

    def list_groups(self):
        return [dict(g) for g in self.groups.values()]

    def create_group(self, name, description="", skills_delivery="off", instructions=None):
        self.calls.append(f"create_group {name}")
        g = self.add_group(name)
        g["description"] = description
        g["skillsDelivery"] = skills_delivery
        if instructions is not None:
            g["instructions"] = instructions
        return dict(g)

    def update_group(self, gid, **fields):
        self.calls.append(f"group {self.groups[gid]['name']}")
        self.groups[gid].update(fields)
        return self.groups[gid]

    # servers with configs (hub connect / disconnect) ------------------------
    def get_server(self, name):
        s = self.servers.get(name)
        if s is None:
            raise HubError(f"GET /api/servers/{name} failed (HTTP 404)", 404)
        return {"name": name, "status": "connected", "tools": [], "config": dict(s.get("config") or {})}

    def create_server(self, name, config):
        self.calls.append(f"create_server {name}")
        if name in self.servers:
            raise HubError("server exists", 400)
        self.servers[name] = {"name": name, "config": dict(config)}
        return self.servers[name]

    def list_revisions(self, sid):
        return [
            {
                "revision": 1,
                "current": True,
                "version": self.skills[sid]["version"],
                "fileCount": len(self.content.get(sid, {})),
            }
        ]

    def restore_revision(self, sid, revision, *, expected_version):
        if self.skills[sid]["version"] != expected_version:
            raise VersionConflict("Hub content changed during restore", 409)
        self.calls.append(f"restore {sid} {revision}")
        return {}
