from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hololab.gateway.registry import NodeRegistry
from hololab.protocol.messages import PackInventoryEntry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_id,new_id,report_id,embedded,accepted",
    [
        ("old", "new", "old", False, False),
        ("old", "new", None, False, False),
        ("old", "new", "old", True, False),
        ("old", "old", "old", False, True),
        ("old", "old", None, False, True),
        (None, None, None, False, True),
        (None, "new", None, True, True),
        ("old", "new", "new", True, True),
    ],
)
async def test_rescan_environment_evidence(prior_id, new_id, report_id, embedded, accepted):
    registry = NodeRegistry(SimpleNamespace(write=AsyncMock()))
    fields = dict(
        name="k4d/test",
        version="0.1.0",
        manifest_hash="manifest",
        code_sha256="code",
        runtime={"mode": "conda", "env": "test"},
        requires={"cuda": "12.6"},
    )
    report = {"status": "satisfied", "checked_at": 1, "prefix": "/env"}
    if report_id is not None:
        report["environment_inventory_id"] = report_id
    prior = PackInventoryEntry(
        **fields,
        environment_inventory_id=prior_id,
        environment=None if embedded else report,
    )
    updated = PackInventoryEntry(
        **fields,
        environment_inventory_id=new_id,
        environment=report if embedded else None,
    )
    session = SimpleNamespace(packs=[prior], envs={"test": "/env"}, pending_environment={})
    registry._sessions["node"] = session
    await registry.replace_packs("node", [updated], session.envs)
    assert session.packs[0].environment == (report if accepted else None)
