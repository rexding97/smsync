"""Keep this machine's MCP key scoped to exactly the groups its views use (least privilege)."""

from __future__ import annotations

from .config import View, load_credentials_file
from .hub import Hub


def wanted_groups(views: list[View]) -> list[str]:
    return sorted({g for v in views for g in v.groups})


def sync_mcp_key_scope(hub: Hub, views: list[View], creds: dict | None = None) -> tuple[str, list[str]]:
    """Update the smsync-managed MCP key so it covers the groups of all views.

    Returns (status, missing_groups). Status is one of:
      "none"    no MCP key managed by smsync on this machine (nothing is created)
      "gone"    the key was deleted on the hub (run `smsync key ensure`)
      "manual"  the key was switched to another access type in the web UI; left alone
      "ok"      already scoped correctly
      "updated" scope changed
    Groups that do not exist on the hub yet are left out and reported as missing.
    """
    creds = creds if creds is not None else load_credentials_file()
    kid = creds.get("mcp_key_id")
    if not kid or not creds.get("mcp_token"):
        return "none", []
    ids = {g["name"]: g["id"] for g in hub.list_groups()}
    names = wanted_groups(views)
    missing = [n for n in names if n not in ids]
    gids = sorted(ids[n] for n in names if n in ids)
    key = next((k for k in hub.list_keys() if k.get("id") == kid), None)
    if key is None:
        return "gone", missing
    if key.get("accessType") != "groups":
        return "manual", missing
    if sorted(key.get("allowedGroups") or []) == gids:
        return "ok", missing
    hub.update_key(key, accessType="groups", allowedGroups=gids)
    return "updated", missing
