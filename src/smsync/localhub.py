"""Local mode: the MCPHub API the sync engine uses, backed by files on this machine.

The store *is* the content of the local "hub": ``list_skills`` reports the store's own files, so the
store's three-way merge always finds ``S == H`` and only records bases, while new skills, group
membership changes and deletions still go through the same intents, backups, deletion limits and
history as with a real hub. Nothing is stored twice.

* skill membership: ``<data>/state/local-registry.json`` (``{"skills": {name: {id, groupIds}}}``)
* groups and MCP servers: ``~/.config/smsync/mcp.json`` (see ``mcpconfig.py``), MCPHub's format

`smsync hub connect` pushes both to a real hub and switches the config to it.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from .hub import VersionConflict
from .localfs import SkillDir, valid_name
from .mcpconfig import McpConfig
from .util import SmsyncError, data_dir, digest_map, read_json, sha256_bytes, write_json

LOCAL_ONLY = "this is a hub feature; local mode has no hub (connect one with `smsync hub connect URL`)"


def registry_path() -> Path:
    return data_dir() / "state" / "local-registry.json"


class LocalHub:
    kind = "local"
    url = "local"

    def __init__(
        self,
        store_dir: Path,
        exclude_files: list[str],
        mcp: McpConfig | None = None,
        registry: Path | None = None,
    ):
        self.store = SkillDir(store_dir, exclude_files)
        self.mcp = mcp or McpConfig()
        self.registry_path = registry or registry_path()
        self.reg = read_json(self.registry_path, None) or {}
        self.reg.setdefault("skills", {})
        self._digests: dict[tuple, str] = {}  # (path, mtime_ns, size) -> sha256

    # ------------------------------------------------------------------ helpers
    def _save(self) -> None:
        write_json(self.registry_path, self.reg)

    def _scan(self, name: str) -> dict[str, str]:
        root = self.store.path(name)
        out = {}
        for rel in self.store.files(name):
            p = root / rel
            st = os.stat(p)
            key = (str(p), st.st_mtime_ns, st.st_size)
            d = self._digests.get(key)
            if d is None:
                d = sha256_bytes(p.read_bytes())
                self._digests[key] = d
            out[rel] = d
        return out

    def _record(self, name: str) -> dict:
        ent = self.reg["skills"][name]
        digests = self._scan(name)
        files = [{"path": p, "digest": "sha256:" + d} for p, d in sorted(digests.items())]
        return {
            "id": ent["id"],
            "version": digest_map(digests),
            "name": name,
            "groupIds": list(ent.get("groupIds") or []),
            "enabled": True,
            "global": False,
            "files": files,
        }

    def _name_of(self, skill_id: str) -> str:
        for n, e in self.reg["skills"].items():
            if e.get("id") == skill_id:
                return n
        raise SmsyncError(f"no local skill with id {skill_id}")

    def reload(self) -> None:
        self._digests.clear()
        self.reg = read_json(self.registry_path, None) or {"skills": {}}
        self.reg.setdefault("skills", {})
        self.mcp.load()

    # ------------------------------------------------------------------ "hub" API: misc
    def public_config(self) -> dict:
        return {"name": "smsync (local)", "version": "local"}

    def login(self, *_a, **_k):
        raise SmsyncError(LOCAL_ONLY)

    # ------------------------------------------------------------------ skills
    def list_skills(self) -> list[dict]:
        # Missing files can be a transient editor save. Only explicit mutations change membership.
        names = set(self.store.names())
        return [self._record(n) for n in sorted(self.reg["skills"]) if n in names]

    def get_file(self, skill_id: str, path: str) -> bytes:
        name = self._name_of(skill_id)
        return (self.store.path(name) / path).read_bytes()

    def upload_skill(self, name: str, files: dict[str, bytes], *, expected_version: str | None = None) -> dict:
        if not valid_name(name):
            raise SmsyncError(f"invalid skill name {name!r}")
        if expected_version is not None and (
            name not in self.reg["skills"] or digest_map(self.store.scan(name)) != expected_version
        ):
            raise VersionConflict("local content changed during upload", 409)
        if self.store.read_all(name) != files:
            self.store.write_skill(name, files)
        ent = self.reg["skills"].setdefault(name, {"id": str(uuid.uuid4()), "groupIds": []})
        ent.setdefault("id", str(uuid.uuid4()))
        self._save()
        return self._record(name)

    def set_publication(self, skill: dict, **changes: Any) -> dict:
        name = self._name_of(skill["id"])
        if "groupIds" in changes:
            known = {g["id"] for g in self.list_groups()}
            self.reg["skills"][name]["groupIds"] = [g for g in dict.fromkeys(changes["groupIds"]) if g in known]
            self._save()
        return self._record(name)

    def delete_skill(self, skill_id: str) -> None:
        name = self._name_of(skill_id)
        self.reg["skills"].pop(name, None)
        self._save()

    def import_skill(self, url: str) -> dict:
        raise SmsyncError("local mode imports skills itself (smsync skill add)")

    # ------------------------------------------------------------------ servers & groups
    def list_servers(self) -> list[dict]:
        return [{"name": n, **c} for n, c in sorted(self.mcp.servers.items())]

    def list_groups(self) -> list[dict]:
        missing = [g for g in self.mcp.groups if not g.get("id")]
        for g in missing:  # deterministic until the next explicit configuration save
            g["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "smsync:local:" + g["name"]))
        return [dict(g) for g in self.mcp.groups]

    def create_group(self, name: str, description: str = "", skills_delivery: str = "off", instructions=None) -> dict:
        g, created = self.mcp.ensure_group(name, description)
        if created:
            g["skillsDelivery"] = skills_delivery
        if instructions is not None:
            g["instructions"] = instructions
        self.mcp.save()
        return dict(g)

    def update_group(self, group_id: str, **fields: Any) -> dict:
        g = self.mcp.group_by_id(group_id)
        if g is None:
            raise SmsyncError(f"no local group with id {group_id}")
        g.update(fields)
        self.mcp.save()
        return dict(g)

    def delete_group(self, group_id: str) -> None:
        g = self.mcp.group_by_id(group_id)
        if g is None:
            raise SmsyncError(f"no local group with id {group_id}")
        self.mcp.groups.remove(g)
        for ent in self.reg["skills"].values():
            ent["groupIds"] = [x for x in ent.get("groupIds") or [] if x != group_id]
        self.mcp.save()
        self._save()

    # ------------------------------------------------------------------ keys (hub only)
    def list_keys(self):
        raise SmsyncError(LOCAL_ONLY)

    def create_key(self, *_a, **_k):
        raise SmsyncError(LOCAL_ONLY)

    def update_key(self, *_a, **_k):
        raise SmsyncError(LOCAL_ONLY)

    def delete_key(self, *_a, **_k):
        raise SmsyncError(LOCAL_ONLY)
