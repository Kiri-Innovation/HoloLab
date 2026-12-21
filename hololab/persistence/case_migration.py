"""Convert historical workflow-local Case values without rewriting run evidence."""

import hashlib
import json

SCHEMA = (
    "ALTER TABLE workflow_cases RENAME TO workflow_cases_legacy",
    """CREATE TABLE workflow_cases (
        case_id TEXT NOT NULL,
        workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        values_json TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        position INTEGER NOT NULL,
        PRIMARY KEY (workflow_id, case_id),
        UNIQUE (workflow_id, name),
        UNIQUE (workflow_id, position)
    )""",
    """INSERT INTO workflow_cases (case_id, workflow_id, name, values_json, revision, position)
       SELECT case_id, workflow_id, name, values_json, revision,
              ROW_NUMBER() OVER (PARTITION BY workflow_id ORDER BY created_ts, case_id)
       FROM workflow_cases_legacy""",
    """CREATE TABLE legacy_case_migration (
        workflow_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        source_values_json TEXT NOT NULL,
        source_revision TEXT NOT NULL,
        initial_values_json TEXT NOT NULL,
        initial_name TEXT NOT NULL
    )""",
    """CREATE TABLE workflow_graph_case_compat (
        workflow_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        last_values_json TEXT NOT NULL,
        last_revision INTEGER NOT NULL,
        FOREIGN KEY (workflow_id, case_id) REFERENCES workflow_cases (workflow_id, case_id) ON DELETE CASCADE
    )""",
    """CREATE VIEW case_attempt_revisions AS
        SELECT a.*, CASE WHEN m.source_revision=a.case_revision THEN '0'
                         ELSE a.case_revision END AS lineage_revision
        FROM case_attempts a LEFT JOIN legacy_case_migration m
        ON m.workflow_id=a.workflow_id AND m.case_id=a.case_id""",
)


async def migrate_cases(conn):
    """Apply inside the same transaction as the schema version update."""
    for statement in SCHEMA:
        await conn.execute(statement)

    rows = await conn.execute_fetchall(
        """SELECT w.workflow_id, w.draft_json, b.bindings_json, n.name
        FROM workflows w
        LEFT JOIN workflow_bindings b USING (workflow_id)
        LEFT JOIN workflow_default_case_names n USING (workflow_id)"""
    )
    for workflow_id, draft_json, bindings_json, name in rows:
        graph = json.loads(draft_json)
        bindings = json.loads(bindings_json) if bindings_json else {}
        modern = bindings.get("_format") == 2
        source = bindings.get("variable_values", {}) if modern else graph.get("variable_values", {})
        declarations = graph.get("variables", {})
        values = {}
        for key, value in source.items():
            alias = declarations.get(key, {}).get("case_value_key")
            target = alias if isinstance(alias, str) and alias else key
            if target in values:
                raise ValueError(
                    f"Ambiguous legacy Case variable identity in workflow {workflow_id}"
                )
            values[target] = value

        label = name or "Default"
        packed = json.dumps(values, allow_nan=False)
        await conn.execute(
            "INSERT INTO workflow_cases VALUES (?, ?, ?, ?, 0, 0)",
            ("default", workflow_id, label, packed),
        )
        await conn.execute(
            "INSERT INTO workflow_graph_case_compat VALUES (?, ?, ?, 0)",
            (workflow_id, "default", packed),
        )
        source_json = json.dumps(
            source, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        source_revision = hashlib.sha256(source_json.encode()).hexdigest()
        await conn.execute(
            "INSERT INTO legacy_case_migration VALUES (?, ?, ?, ?, ?, ?)",
            (workflow_id, "default", source_json, source_revision, packed, label),
        )
        if "variable_values" in graph:
            del graph["variable_values"]
            await conn.execute(
                "UPDATE workflows SET draft_json=? WHERE workflow_id=?",
                (json.dumps(graph), workflow_id),
            )
        if modern and "variable_values" in bindings:
            del bindings["variable_values"]
            await conn.execute(
                "UPDATE workflow_bindings SET bindings_json=? WHERE workflow_id=?",
                (json.dumps(bindings), workflow_id),
            )

    await conn.execute("DROP TABLE workflow_cases_legacy")
    await conn.execute("DROP TABLE workflow_default_case_names")
