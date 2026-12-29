from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def summary(path: Path, **_kwargs: Any) -> dict[str, Any]:
    path = Path(path)
    fields: dict[str, Any] = {"dir": str(path)}
    session = path / "viewer_session.json"
    if session.is_file():
        try:
            payload = json.loads(session.read_text(encoding="utf-8"))
            fields["mode"] = payload.get("mode")
            fields["viewer_url"] = payload.get("viewer_url")
            fields["checkpoint"] = payload.get("checkpoint")
            fields["ready"] = payload.get("ready_line_seen")
        except json.JSONDecodeError as exc:
            fields["session_error"] = str(exc)
    else:
        fields["missing"] = "viewer_session.json"
    return {"fields": fields}