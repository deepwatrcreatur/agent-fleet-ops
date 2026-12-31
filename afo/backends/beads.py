"""beads-q: the durable work queue, read from its JSONL file."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def collect_beads(repo: str | None, jsonl_path: str | None) -> dict[str, Any]:
    path = Path(jsonl_path) if jsonl_path else Path(os.path.expanduser(f"~/flakes-worktrees/{repo}/beads/.beads/issues.jsonl"))
    out: dict[str, Any] = {"repo": repo or path.parent.parent.name, "path": str(path), "beads": []}
    if not path.exists():
        return out
    items: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items.append(
            {
                "id": obj.get("id"),
                "title": obj.get("title"),
                "status": obj.get("status", "open"),
                "priority": obj.get("priority", 2),
                "assignee": obj.get("assignee"),
                "external_ref": obj.get("external_ref"),
                "labels": obj.get("labels") or [],
            }
        )
    order = {"in_progress": 0, "blocked": 1, "open": 2, "deferred": 3, "closed": 4}
    items.sort(key=lambda b: (order.get(str(b["status"]), 9), int(b["priority"]), str(b["title"])))
    out["beads"] = items
    return out
