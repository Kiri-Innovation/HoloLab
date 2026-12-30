"""Forward-only SQL migrations.

Each migration is a numbered SQL block applied in order. The current schema
version is stored in a ``schema_version`` table with one row.

Rationale for not using Alembic: our schema is small, and shipping raw SQL is
easier for open-source contributors to read and modify than Python migration
scripts. See docs/architecture.md#persistence.
"""

from __future__ import annotations

import aiosqlite

# NB: SQL identifiers are lowercased throughout. Keep this list append-only —
# once a version ships, its statements are immutable. New changes append a new
# migration.
MIGRATIONS: list[tuple[int, str]] = [
    # V1: initial schema. V2: handles gets output_port_name so the executor
    # can map produced handles back to declared output ports without relying
    # on tag conventions.
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS nodes (
            node_id       TEXT PRIMARY KEY,
            node_name     TEXT NOT NULL,
            session_id    TEXT,
            advertised_url TEXT,
            gpu_json      TEXT,
            last_seen_ts  REAL,
            created_ts    REAL NOT NULL,
            online        INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS packs (
            node_id       TEXT NOT NULL,
            name          TEXT NOT NULL,
            version       TEXT NOT NULL,
            manifest_hash TEXT NOT NULL,
            PRIMARY KEY (node_id, name, version),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS workflows (
            workflow_id   TEXT PRIMARY KEY,
            name          TEXT NOT NULL,
            draft_json    TEXT NOT NULL,
            updated_ts    REAL NOT NULL,
            created_ts    REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS snapshots (
            snapshot_id   TEXT PRIMARY KEY,
            workflow_id   TEXT NOT NULL,
            graph_json    TEXT NOT NULL,
            created_ts    REAL NOT NULL,
            FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS jobs (
            job_id            TEXT PRIMARY KEY,
            snapshot_id       TEXT,
            workflow_id       TEXT NOT NULL,
            node_id           TEXT,
            algorithm_name    TEXT NOT NULL,
            algorithm_version TEXT NOT NULL,
            params_json       TEXT NOT NULL,
            input_handles_json TEXT NOT NULL,
            state             TEXT NOT NULL,
            progress_current  INTEGER,
            progress_total    INTEGER,
            fail_reason       TEXT,
            fail_exit_code    INTEGER,
            fail_message      TEXT,
            created_ts        REAL NOT NULL,
            updated_ts        REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state);
        CREATE INDEX IF NOT EXISTS ix_jobs_node  ON jobs(node_id);

        -- Append-only event log; current job state is derivable from this
        -- table alone. The `jobs` row is a materialized cache.
        CREATE TABLE IF NOT EXISTS job_events (
            event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      TEXT NOT NULL,
            kind        TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            ts          REAL NOT NULL,
            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_job_events_job ON job_events(job_id);

        CREATE TABLE IF NOT EXISTS handles (
            handle_id     TEXT PRIMARY KEY,
            node_id       TEXT NOT NULL,
            job_id        TEXT,
            kind          TEXT NOT NULL,
            tags_json     TEXT NOT NULL,
            path          TEXT NOT NULL,
            size_bytes    INTEGER,
            sha256        TEXT,
            created_ts    REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_handles_node ON handles(node_id);
        CREATE INDEX IF NOT EXISTS ix_handles_job  ON handles(job_id);
        """,
    ),
    (
        2,
        """
        ALTER TABLE handles ADD COLUMN output_port_name TEXT;
        """,
    ),
    # V3: jobs gets graph_node_id so WS job events carry the workflow-graph
    # node id — the frontend uses it to map runtime status back onto the
    # right blueprint node without a separate lookup.
    (
        3,
        """
        ALTER TABLE jobs ADD COLUMN graph_node_id TEXT;
        """,
    ),
    # V4: nodes gets node_token so identity survives node process restarts
    # without a fresh UUID being minted on every reconnect. Pre-existing
    # rows carry NULL and are treated as "no established secret yet" — the
    # first time such a node reconnects with an id we mint a token and
    # start requiring it thereafter (see NodeRegistry.register).
    (
        4,
        """
        ALTER TABLE nodes ADD COLUMN node_token TEXT;
        """,
    ),
    # V5: job_logs — append-only line-per-row stdout/stderr. Live frontends
    # already get lines over the WS ``log_chunk`` fanout, but agents pull a
    # tail after the fact via GET /api/jobs/{id}/log without holding a WS
    # open. FK cascades on job deletion so workflow purges clean logs too.
    (
        5,
        """
        CREATE TABLE IF NOT EXISTS job_logs (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            stream TEXT NOT NULL,
            line   TEXT NOT NULL,
            ts     REAL NOT NULL,
            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_job_logs_job_id ON job_logs(job_id, id);
        """,
    ),
    # V6: jobs gets ``reused_from_job_id`` so the rerun-from-node flow can
    # mark upstream steps as "reused this old job's outputs" without
    # duplicating handle rows. NULL for regular jobs; set to the old
    # snapshot's job_id when the rerun copies its outputs.
    (
        6,
        """
        ALTER TABLE jobs ADD COLUMN reused_from_job_id TEXT;
        """,
    ),
    # V7: handles gets a ``deleted_ts`` marker so the Artifacts page can
    # distinguish user-initiated cleanup from "file disappeared out from
    # under us" — the runs list still needs the row for history even
    # after the on-disk directory is gone. NULL = never user-deleted;
    # non-null = timestamp when we called the node's artifact_delete
    # frame. Files can also vanish for other reasons (external cleanup,
    # workspace_root move) — those show as ``dead`` from the live FS
    # check, not ``deleted``.
    (
        7,
        """
        ALTER TABLE handles ADD COLUMN deleted_ts REAL;
        CREATE INDEX IF NOT EXISTS ix_handles_deleted ON handles(deleted_ts);
        """,
    ),
    # V8: the lineage-first snapshot model. Historically a job belonged to
    # exactly one snapshot (jobs.snapshot_id column). The new model treats
    # a snapshot as a set of ``graph_node_id → job_id`` mappings: dispatch
    # can *extend* an existing snapshot when the new job consumes only
    # artifacts already produced in it (Continue), or *fork* into a new
    # snapshot when the target graph node already has a produced artifact
    # in the base snapshot (Fork). A given job — including data-source
    # jobs whose output outlives one run — can therefore belong to many
    # snapshots at once.
    #
    # ``snapshot_jobs`` is the many-to-many bridge. ``jobs.snapshot_id``
    # is retained as the *first* (originating) snapshot for backward
    # compatibility; new code queries via ``snapshot_jobs`` and treats
    # ``jobs.snapshot_id`` as an indexing hint, not a truth. The row is
    # deliberately narrow (no state, no timestamp) — job state lives on
    # ``jobs``; per-snapshot timing is derivable from ``jobs.updated_ts``.
    #
    # ``snapshots.parent_snapshot_id`` records fork provenance so the UI
    # can show "S-prime forked from S at node X" without walking every job.
    # NULL for snapshots created by the classic "run whole workflow"
    # path or by Continue on the first dispatch of a workflow.
    #
    # Backfill: every ``done`` job with a snapshot_id becomes one
    # snapshot_jobs row. Rerun-from's pre-existing ``reused_from_job_id``
    # semantics (which used to synthesise fake job rows for reused
    # upstream nodes in the forked snapshot) become expressible as
    # snapshot_jobs rows that reference the *original* job directly —
    # so backfill also promotes each historical reused row to point at
    # its origin.
    (
        8,
        """
        CREATE TABLE IF NOT EXISTS snapshot_jobs (
            snapshot_id    TEXT NOT NULL,
            job_id         TEXT NOT NULL,
            graph_node_id  TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, job_id),
            FOREIGN KEY (snapshot_id) REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
            FOREIGN KEY (job_id)      REFERENCES jobs(job_id)          ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_snapshot_jobs_snap
            ON snapshot_jobs(snapshot_id);
        CREATE INDEX IF NOT EXISTS ix_snapshot_jobs_job
            ON snapshot_jobs(job_id);
        CREATE INDEX IF NOT EXISTS ix_snapshot_jobs_gnode
            ON snapshot_jobs(snapshot_id, graph_node_id);

        ALTER TABLE snapshots ADD COLUMN parent_snapshot_id TEXT;

        -- Backfill: every done job that had a snapshot_id becomes a
        -- snapshot_jobs row. Reused rows (state=done, reused_from_job_id
        -- non-null) already point at the origin's outputs via that
        -- column; under the new model they collapse — we skip inserting
        -- the reused row itself and instead attribute the ORIGIN job to
        -- the reused row's snapshot. This gives the new snapshot direct
        -- access to the same artifact through the same origin job.
        --
        -- Historical data may contain orphan jobs whose ``snapshot_id``
        -- references a snapshot that was CASCADE-deleted with its
        -- workflow. Filter those out via EXISTS so the FK constraint
        -- on ``snapshot_jobs.snapshot_id`` doesn't reject the whole
        -- migration.
        INSERT OR IGNORE INTO snapshot_jobs (snapshot_id, job_id, graph_node_id)
        SELECT snapshot_id, job_id, graph_node_id
          FROM jobs
         WHERE state = 'done'
           AND snapshot_id IS NOT NULL
           AND graph_node_id IS NOT NULL
           AND reused_from_job_id IS NULL
           AND EXISTS (
               SELECT 1 FROM snapshots s
                WHERE s.snapshot_id = jobs.snapshot_id
           );

        -- Promote each historical reused row: attribute the origin job
        -- to the reused row's snapshot at the same graph_node_id. Same
        -- orphan-filter (both the reused row's snapshot and the origin
        -- job must still exist).
        INSERT OR IGNORE INTO snapshot_jobs (snapshot_id, job_id, graph_node_id)
        SELECT reused.snapshot_id, reused.reused_from_job_id, reused.graph_node_id
          FROM jobs AS reused
          JOIN jobs AS origin ON origin.job_id = reused.reused_from_job_id
         WHERE reused.state = 'done'
           AND reused.snapshot_id IS NOT NULL
           AND reused.graph_node_id IS NOT NULL
           AND reused.reused_from_job_id IS NOT NULL
           AND origin.state = 'done'
           AND EXISTS (
               SELECT 1 FROM snapshots s
                WHERE s.snapshot_id = reused.snapshot_id
           );
        """,
    ),
]


MIGRATIONS.append(
    (
        9,
        # Strip ``flops_executor_id`` from every persisted graph_json /
        # draft_json blob. An earlier draft of the Cobrowser integration
        # (see docs/cobrowser-integration.md) put the field on the graph
        # node cosmetic allowlist; that was reverted in favour of a
        # compute-node-level setting on ``NodeConfig``. Any workflow
        # that got saved during the aborted refactor now trips
        # ``WorkflowGraph.extra='forbid'`` on load. This one-shot
        # rewrite drops the key wherever it appears — the field never
        # carried semantic value here, so removal is safe. Guarded by
        # ``json_extract`` so we only touch rows that actually contain
        # the string, keeping the migration fast on healthy DBs.
        """
        UPDATE workflows
           SET draft_json = (
               WITH nodes AS (
                   SELECT key, value FROM json_each(json_extract(draft_json, '$.nodes'))
               ),
               scrubbed_nodes AS (
                   SELECT json_group_array(
                       json_remove(value, '$.flops_executor_id')
                   ) AS arr
                   FROM nodes
               )
               SELECT json_set(
                   draft_json,
                   '$.nodes',
                   json(scrubbed_nodes.arr)
               ) FROM scrubbed_nodes
           )
         WHERE draft_json LIKE '%flops_executor_id%';

        UPDATE snapshots
           SET graph_json = (
               WITH nodes AS (
                   SELECT key, value FROM json_each(json_extract(graph_json, '$.nodes'))
               ),
               scrubbed_nodes AS (
                   SELECT json_group_array(
                       json_remove(value, '$.flops_executor_id')
                   ) AS arr
                   FROM nodes
               )
               SELECT json_set(
                   graph_json,
                   '$.nodes',
                   json(scrubbed_nodes.arr)
               ) FROM scrubbed_nodes
           )
         WHERE graph_json LIKE '%flops_executor_id%';
        """,
    ),
)

# V10: arrayed<T> fan-out — a graph node whose pack is ``arrayable`` and
# whose ``arrayed_toggle`` is on becomes one *parent* job + N *shard* jobs,
# one per element of its arrayed inputs. Both new columns are additive and
# NULL for every existing row (regular non-fan-out jobs).
#
# ``parent_job_id``  — set on shard jobs; points at the parent job row.
#                       NULL on parent jobs and on regular jobs.
# ``shard_element_id`` — set on shard jobs; the sorted subdir name
#                       (element key) this shard is processing.
#
# The parent job never dispatches to a compute node — the framework runs it
# as a coordinator that fans-out to shards and aggregates their registered
# handles into one parent output handle. Sequential in v1 (parallelism knob
# is a follow-up).
#
# Indexed on parent_job_id so the "shards of this parent" query the
# scheduler runs on every fan-in doesn't scan the whole table.
MIGRATIONS.append(
    (
        10,
        """
        ALTER TABLE jobs ADD COLUMN parent_job_id TEXT;
        ALTER TABLE jobs ADD COLUMN shard_element_id TEXT;
        CREATE INDEX IF NOT EXISTS ix_jobs_parent ON jobs(parent_job_id);
        """,
    )
)


# V11 — record the moment a job enters RUNNING state so the frontend can
# show live elapsed time without depending on updated_ts (which only moves
# when a WS event arrives, freezing the display on silent long-running jobs).
MIGRATIONS.append(
    (
        11,
        """
        ALTER TABLE jobs ADD COLUMN started_ts REAL;
        """,
    )
)


# V12 — per-run user annotations: favorite flag (置顶) and freeform Markdown
# note. Both are NULL-safe on existing rows (favorite defaults to 0 / false,
# note to NULL / empty). The PATCH endpoint updates them independently;
# the GET /api/workflows/{id}/runs list includes both fields.
MIGRATIONS.append(
    (
        12,
        """
        ALTER TABLE snapshots ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE snapshots ADD COLUMN note TEXT;
        """,
    )
)


# V13 — planned shard count on fan-out parent jobs. Set once at fan-out
# start (element list enumerated, before the first shard is dispatched)
# and never mutated. NULL on shards + regular jobs + on pre-V13 parents
# loaded from an older gateway. Fixes the "progress n / n+2 grows to
# 101/101" bug where the frontend derived ``total`` from the row-count of
# jobs that already exist — shards are lazily created, so the denominator
# grew as new shards were dispatched. With ``expected_shards`` the total
# is a plan, not an observation.
MIGRATIONS.append(
    (
        13,
        """
        ALTER TABLE jobs ADD COLUMN expected_shards INTEGER;
        """,
    )
)


# V14 — batched shards (Candidate A). A shard job that processes B > 1
# elements in one subprocess carries the full list in
# ``shard_element_ids_json`` (JSON array). The scalar ``shard_element_id``
# is kept in sync with the FIRST element for backward-compat display
# and for downstream code that groups / sorts by a single string. NULL
# on all pre-V14 rows and on batch_size=1 shards (they use only the
# scalar column, byte-for-byte identical to pre-V14).
MIGRATIONS.append(
    (
        14,
        """
        ALTER TABLE jobs ADD COLUMN shard_element_ids_json TEXT;
        """,
    )
)


# V15 — Library registry and durable resumable upload bookkeeping.
MIGRATIONS.append(
    (
        15,
        """
        CREATE TABLE library_folders (
            folder_id TEXT PRIMARY KEY,
            parent_id TEXT REFERENCES library_folders(folder_id),
            name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            created_ts REAL NOT NULL,
            UNIQUE(parent_id, normalized_name)
        );
        INSERT INTO library_folders VALUES ('root', NULL, '', '', 0);
        CREATE TABLE library_resources (
            resource_id TEXT PRIMARY KEY,
            folder_id TEXT NOT NULL REFERENCES library_folders(folder_id),
            name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            current_version INTEGER NOT NULL DEFAULT 1 CHECK(current_version > 0),
            lifecycle TEXT NOT NULL DEFAULT 'active',
            delete_epoch INTEGER NOT NULL DEFAULT 0,
            delete_requested_ts REAL,
            deleted_ts REAL,
            created_ts REAL NOT NULL
        );
        CREATE UNIQUE INDEX ix_library_resource_name
            ON library_resources(folder_id, normalized_name) WHERE deleted_ts IS NULL;
        CREATE TABLE library_resource_versions (
            resource_id TEXT NOT NULL REFERENCES library_resources(resource_id),
            version INTEGER NOT NULL CHECK(version > 0),
            storage TEXT NOT NULL DEFAULT 'file',
            resource_type TEXT NOT NULL DEFAULT 'generic',
            tags_json TEXT NOT NULL DEFAULT '[]',
            type_metadata_json TEXT NOT NULL DEFAULT '{}',
            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
            sha256 TEXT,
            manifest_sha256 TEXT,
            ingest_state TEXT NOT NULL DEFAULT 'uploading',
            created_ts REAL NOT NULL,
            PRIMARY KEY(resource_id, version)
        );
        CREATE TABLE library_placements (
            resource_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            node_id TEXT NOT NULL REFERENCES nodes(node_id),
            root_generation INTEGER NOT NULL DEFAULT 1,
            relative_path TEXT NOT NULL,
            desired_state TEXT NOT NULL DEFAULT 'present',
            observed_state TEXT NOT NULL DEFAULT 'pending',
            verified_sha256 TEXT,
            verified_ts REAL,
            delete_ack_epoch INTEGER,
            last_error TEXT,
            PRIMARY KEY(resource_id, version, node_id),
            FOREIGN KEY(resource_id, version)
                REFERENCES library_resource_versions(resource_id, version)
        );
        CREATE TABLE library_upload_sessions (
            upload_id TEXT PRIMARY KEY,
            resource_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            expected_size INTEGER NOT NULL CHECK(expected_size >= 0),
            expected_sha256 TEXT NOT NULL,
            chunk_size INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'uploading',
            reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes >= 0),
            staging_key TEXT NOT NULL UNIQUE,
            created_ts REAL NOT NULL,
            last_activity_ts REAL NOT NULL,
            expires_ts REAL,
            last_error TEXT,
            FOREIGN KEY(resource_id, version)
                REFERENCES library_resource_versions(resource_id, version)
        );
        CREATE TABLE library_upload_parts (
            upload_id TEXT NOT NULL REFERENCES library_upload_sessions(upload_id),
            part_index INTEGER NOT NULL CHECK(part_index >= 0),
            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
            sha256 TEXT NOT NULL,
            PRIMARY KEY(upload_id, part_index)
        );
        CREATE TABLE library_transfers (
            transfer_id TEXT PRIMARY KEY,
            resource_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            target_node_id TEXT NOT NULL REFERENCES nodes(node_id),
            source_ref TEXT,
            state TEXT NOT NULL DEFAULT 'pending',
            confirmed_bytes INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_ts REAL,
            lease_until REAL,
            delete_epoch INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            FOREIGN KEY(resource_id, version)
                REFERENCES library_resource_versions(resource_id, version)
        );
        CREATE UNIQUE INDEX ix_library_active_transfer
            ON library_transfers(resource_id, version, target_node_id)
            WHERE state IN ('pending', 'running', 'waiting');
        CREATE TABLE library_staging_objects (
            staging_id TEXT PRIMARY KEY,
            resource_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            storage_key TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            created_ts REAL NOT NULL,
            expires_ts REAL,
            FOREIGN KEY(resource_id, version)
                REFERENCES library_resource_versions(resource_id, version)
        );
        """,
    )
)


# V16 — fencing tokens for leased node-pulled Library transfers.
MIGRATIONS.append((16, "ALTER TABLE library_transfers ADD COLUMN lease_token TEXT;"))


# V17 — source selection, outbound relay jobs and upload ownership.
MIGRATIONS.append(
    (
        17,
        """
    ALTER TABLE library_transfers ADD COLUMN action TEXT NOT NULL DEFAULT 'download';
    ALTER TABLE library_transfers ADD COLUMN route TEXT NOT NULL DEFAULT 'gateway_staging';
    ALTER TABLE library_transfers ADD COLUMN source_node_id TEXT;
    ALTER TABLE library_transfers ADD COLUMN relay_transfer_id TEXT;
    ALTER TABLE library_transfers ADD COLUMN fallback_reason TEXT;
    ALTER TABLE library_upload_sessions ADD COLUMN purpose TEXT NOT NULL DEFAULT 'ingest';
    ALTER TABLE library_upload_sessions ADD COLUMN uploader_node_id TEXT;
    DROP INDEX ix_library_active_transfer;
    CREATE UNIQUE INDEX ix_library_active_transfer ON library_transfers(resource_id,version,target_node_id)
        WHERE state IN ('pending','running','waiting','waiting_source');
""",
    )
)


# V18 — durable Library namespace operations. Namespace writes are serialized
# while a physical rename is awaiting receipts; reads and receipts remain live.
MIGRATIONS.append(
    (
        18,
        """
CREATE TABLE library_operations (
 operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL, entity_id TEXT NOT NULL,
 old_path TEXT NOT NULL, new_path TEXT, new_name TEXT, state TEXT NOT NULL,
 created_ts REAL NOT NULL
);
CREATE TABLE library_operation_nodes (
 operation_id TEXT NOT NULL REFERENCES library_operations(operation_id),
 node_id TEXT NOT NULL REFERENCES nodes(node_id), payload TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 next_retry_ts REAL NOT NULL DEFAULT 0, last_error TEXT,
 PRIMARY KEY(operation_id,node_id)
);
"""
        + "\n".join(
            f"CREATE TRIGGER library_namespace_{table}_{action.lower()} BEFORE {action} ON library_{table} "
            "WHEN EXISTS(SELECT 1 FROM library_operations WHERE state='pending') "
            "BEGIN SELECT RAISE(ABORT,'Library directory operation is pending; wait for node acknowledgements'); END;"
            for table in ("folders", "resources", "placements", "transfers", "upload_sessions")
            for action in ("INSERT", "UPDATE", "DELETE")
        ),
    )
)


# V19 — remember directory recipients even after resource GC removes placements.
MIGRATIONS.append(
    (
        19,
        """
CREATE TABLE library_folder_nodes (
 folder_id TEXT NOT NULL REFERENCES library_folders(folder_id) ON DELETE CASCADE,
 node_id TEXT NOT NULL REFERENCES nodes(node_id),
 PRIMARY KEY(folder_id,node_id)
);
INSERT OR IGNORE INTO library_folder_nodes(folder_id,node_id)
WITH RECURSIVE owners(folder_id,node_id) AS (
 SELECT r.folder_id,p.node_id FROM library_placements p JOIN library_resources r USING(resource_id)
 UNION
 SELECT o.entity_id,n.node_id FROM library_operations o JOIN library_operation_nodes n USING(operation_id)
 JOIN library_folders f ON f.folder_id=o.entity_id WHERE o.kind='rename_folder' AND n.state='completed'
 UNION
 SELECT f.parent_id,o.node_id FROM owners o JOIN library_folders f USING(folder_id) WHERE f.parent_id IS NOT NULL
) SELECT folder_id,node_id FROM owners;
CREATE TRIGGER library_remember_directory_recipient AFTER INSERT ON library_placements
BEGIN
 INSERT OR IGNORE INTO library_folder_nodes(folder_id,node_id)
 SELECT folder_id,NEW.node_id FROM (
  WITH RECURSIVE ancestors(folder_id) AS (
   SELECT folder_id FROM library_resources WHERE resource_id=NEW.resource_id
   UNION
   SELECT f.parent_id FROM library_folders f JOIN ancestors a USING(folder_id) WHERE f.parent_id IS NOT NULL
  ) SELECT folder_id FROM ancestors
 );
END;
""",
    )
)


# V20 — durable recursive deletion snapshots; keep resource GC writable.
MIGRATIONS.append(
    (
        20,
        """
ALTER TABLE library_operations ADD COLUMN payload TEXT;
"""
        + "\n".join(
            f"CREATE TRIGGER library_cascade_{table}_insert BEFORE INSERT ON library_{table} "
            "WHEN EXISTS(SELECT 1 FROM library_operations WHERE state='cascading') "
            "BEGIN SELECT RAISE(ABORT,'Library directory operation is pending; recursive deletion is in progress'); END;"
            for table in ("folders", "resources", "upload_sessions")
        )
        + "\n".join(
            f"CREATE TRIGGER library_cascade_transfers_{action.lower()} BEFORE {action} ON library_transfers "
            "WHEN NEW.action<>'delete' AND NEW.state IN ('pending','running','waiting','waiting_source') "
            "AND EXISTS(SELECT 1 FROM library_operations WHERE state='cascading') "
            "BEGIN SELECT RAISE(ABORT,'Library directory operation is pending; recursive deletion is in progress'); END;"
            for action in ("INSERT", "UPDATE")
        ),
    )
)


MIGRATIONS.append(
    (
        21,
        """
CREATE TABLE snapshot_preparation_errors (snapshot_id TEXT PRIMARY KEY REFERENCES snapshots(snapshot_id) ON DELETE CASCADE, message TEXT NOT NULL);
CREATE TABLE constant_values (
 digest TEXT PRIMARY KEY, value_json TEXT NOT NULL
);
CREATE TABLE snapshot_constants (
 snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
 graph_node_id TEXT NOT NULL, output_port TEXT NOT NULL,
 digest TEXT NOT NULL REFERENCES constant_values(digest),
 PRIMARY KEY(snapshot_id, graph_node_id, output_port)
);
CREATE TABLE constant_materializations (
 digest TEXT NOT NULL REFERENCES constant_values(digest), node_id TEXT NOT NULL,
 handle_id TEXT NOT NULL REFERENCES handles(handle_id),
 PRIMARY KEY(digest, node_id)
);
""",
    )
)


# V22 — one durable camera/view state per workflow.  It deliberately lives
# outside the graph JSON: changing the operator's viewpoint must not race the
# graph's optimistic-lock / autosave path.
MIGRATIONS.append(
    (
        22,
        """
CREATE TABLE workflow_viewer_views (
 workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 view_json TEXT NOT NULL,
 updated_ts REAL NOT NULL
);
""",
    )
)


MIGRATIONS.append(
    (
        23,
        """
CREATE TABLE snapshot_input_values (
 snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
 graph_node_id TEXT NOT NULL, input_port TEXT NOT NULL,
 digest TEXT NOT NULL REFERENCES constant_values(digest),
 PRIMARY KEY(snapshot_id, graph_node_id, input_port)
);
CREATE VIEW snapshot_value_bindings AS
 SELECT snapshot_id, graph_node_id, digest FROM snapshot_constants
 UNION ALL SELECT snapshot_id, graph_node_id, digest FROM snapshot_input_values;
""",
    )
)


MIGRATIONS.append(
    (
        24,
        """
CREATE TABLE workflow_bindings (
 workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 bindings_json TEXT NOT NULL
);
""",
    )
)


MIGRATIONS.append(
    (
        25,
        """
CREATE TABLE execution_preparations (
 token TEXT PRIMARY KEY,
 workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 revision TEXT NOT NULL,
 graph_json TEXT NOT NULL,
 created_ts REAL NOT NULL
);
CREATE TABLE execution_submissions (
 request_id TEXT PRIMARY KEY,
 request_fingerprint TEXT NOT NULL,
 response_json TEXT,
 created_ts REAL NOT NULL
);
""",
    )
)


MIGRATIONS.append(
    (
        26,
        """
CREATE TABLE job_code_identities (
 job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
 record_json TEXT NOT NULL
);
""",
    )
)


MIGRATIONS.append(
    (
        27,
        """
CREATE TABLE published_as_notes (
 snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
 graph_node_id TEXT NOT NULL,
 published_name TEXT NOT NULL,
 published_version TEXT NOT NULL,
 note_json TEXT NOT NULL,
 PRIMARY KEY(snapshot_id, graph_node_id, published_name, published_version)
);
""",
    )
)


MIGRATIONS.append(
    (
        28,
        """
CREATE TABLE workflow_recipe_files (workflow_id TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE workflow_recipe_intents (workflow_id TEXT PRIMARY KEY, digest TEXT NOT NULL, name TEXT NOT NULL, graph_json TEXT NOT NULL);
""",
    )
)


# A node may remove bytes before its acknowledgement is lost. Keep a durable
# fence so a restart/timeout cannot make those bytes eligible for inheritance.
# Existing jobs, handles and snapshot membership need no data backfill.
MIGRATIONS.append(
    (
        29,
        """
CREATE TABLE artifact_cleanup_claims (
 handle_id TEXT PRIMARY KEY,
 node_id TEXT NOT NULL,
 path TEXT NOT NULL,
 storage TEXT NOT NULL,
 started_ts REAL NOT NULL
);
CREATE TABLE snapshot_cleanup_claims (
 snapshot_id TEXT PRIMARY KEY REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
 started_ts REAL NOT NULL
);
""",
    )
)

MIGRATIONS.append(
    (
        30,
        """
CREATE TABLE handle_facts (
 handle_id TEXT PRIMARY KEY REFERENCES handles(handle_id) ON DELETE CASCADE,
 dim_labels_json TEXT NOT NULL,
 tags_json TEXT NOT NULL,
 facts_json TEXT,
 schema_version INTEGER NOT NULL,
 status TEXT NOT NULL,
 error TEXT,
 updated_ts REAL NOT NULL
);
""",
    )
)


# V31 — artifact relocation, durable maintenance fences and location CAS.
MIGRATIONS.append(
    (
        31,
        """

ALTER TABLE handles ADD COLUMN location_version INTEGER NOT NULL DEFAULT 0;
CREATE TABLE artifact_migrations (
 migration_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, source TEXT NOT NULL,
 target TEXT NOT NULL, scope TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'planned',
 plan_digest TEXT NOT NULL, plan_json TEXT NOT NULL, idempotency_key TEXT UNIQUE,
 epoch INTEGER NOT NULL DEFAULT 0, error TEXT, created_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE TABLE artifact_migration_units (
 unit_id TEXT PRIMARY KEY, migration_id TEXT NOT NULL REFERENCES artifact_migrations,
 source TEXT NOT NULL, target TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'planned',
 receipt_json TEXT, lease_token TEXT, lease_until REAL, epoch INTEGER NOT NULL DEFAULT 0,
 UNIQUE(migration_id,source)
);
CREATE TABLE artifact_migration_handles (
 migration_id TEXT NOT NULL REFERENCES artifact_migrations, unit_id TEXT NOT NULL,
 handle_id TEXT NOT NULL REFERENCES handles, old_path TEXT NOT NULL, new_path TEXT NOT NULL,
 expected_version INTEGER NOT NULL, PRIMARY KEY(migration_id,handle_id)
);
CREATE TABLE artifact_migration_claims (
 migration_id TEXT PRIMARY KEY REFERENCES artifact_migrations, node_id TEXT NOT NULL UNIQUE,
 source TEXT NOT NULL, epoch INTEGER NOT NULL, started_ts REAL NOT NULL
);
CREATE TABLE artifact_path_aliases (
 old_path TEXT PRIMARY KEY, new_path TEXT NOT NULL, backup_path TEXT NOT NULL,
 migration_id TEXT NOT NULL REFERENCES artifact_migrations, state TEXT NOT NULL,
 source_identity TEXT NOT NULL
);
CREATE TRIGGER artifact_migration_stale_location BEFORE UPDATE OF path ON handles
WHEN NEW.path<>OLD.path AND NEW.location_version<>OLD.location_version+1
BEGIN SELECT RAISE(ABORT,'stale artifact location; locate again'); END;
CREATE TRIGGER artifact_migration_handles_update BEFORE UPDATE ON handles
WHEN EXISTS(SELECT 1 FROM artifact_migration_claims c WHERE c.node_id=OLD.node_id)
AND NOT (NEW.location_version=OLD.location_version+1 AND EXISTS(
 SELECT 1 FROM artifact_migration_handles mh JOIN artifact_migrations m USING(migration_id)
 WHERE mh.handle_id=OLD.handle_id AND (
 (m.state='prepared' AND NEW.path=mh.new_path AND OLD.path=mh.old_path)
 OR (m.state='rolling_back' AND NEW.path=mh.old_path AND OLD.path=mh.new_path))))
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
CREATE TRIGGER artifact_migration_handles_insert BEFORE INSERT ON handles
WHEN EXISTS(SELECT 1 FROM artifact_migration_claims c WHERE c.node_id=NEW.node_id)
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
CREATE TRIGGER artifact_migration_handles_delete BEFORE DELETE ON handles
WHEN EXISTS(SELECT 1 FROM artifact_migration_claims c WHERE c.node_id=OLD.node_id)
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
CREATE TRIGGER artifact_migration_cleanup_insert BEFORE INSERT ON artifact_cleanup_claims
WHEN EXISTS(SELECT 1 FROM artifact_migration_claims c WHERE c.node_id=NEW.node_id)
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
CREATE TRIGGER artifact_migration_jobs_insert BEFORE INSERT ON jobs
WHEN EXISTS(SELECT 1 FROM artifact_migration_claims c WHERE NEW.node_id IS NULL OR c.node_id=NEW.node_id)
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
CREATE TRIGGER artifact_migration_jobs_dispatch BEFORE UPDATE ON jobs
WHEN NEW.state IN ('pending','assigned','running','orphaned') AND EXISTS(
 SELECT 1 FROM artifact_migration_claims c WHERE NEW.node_id IS NULL OR c.node_id=NEW.node_id)
BEGIN SELECT RAISE(ABORT,'artifact migration maintenance freeze'); END;
""",
    )
)


MIGRATIONS.append(
    (
        32,
        """
CREATE TABLE workflow_files (
 id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, mtime_seen REAL NOT NULL
);
""",
    )
)

# V33: restart-surviving derived facts. The fingerprint remains part of the
# row and is compared by the owning subsystem before payload reuse.
MIGRATIONS.append(
    (
        33,
        """
CREATE TABLE IF NOT EXISTS persistent_cache (
 cache_kind TEXT NOT NULL, cache_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
 payload_json TEXT NOT NULL, created_ts REAL NOT NULL, verified_ts REAL NOT NULL,
 PRIMARY KEY (cache_kind, cache_key)
);
""",
    )
)


MIGRATIONS.append(
    (
        34,
        """
CREATE TABLE IF NOT EXISTS workflow_device_bindings (
 workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 logical_id TEXT NOT NULL,
 node_id TEXT NOT NULL,
 updated_ts REAL NOT NULL,
 PRIMARY KEY (workflow_id, logical_id)
);
CREATE TABLE IF NOT EXISTS workflow_device_binding_revisions (
 workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
""",
    )
)


MIGRATIONS.append(
    (
        35,
        """
ALTER TABLE snapshots ADD COLUMN case_id TEXT;
CREATE TABLE workflow_cases (
 case_id TEXT PRIMARY KEY,
 workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 name TEXT NOT NULL,
 values_json TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0,
 created_ts REAL NOT NULL,
 UNIQUE(workflow_id, name)
);
CREATE TABLE case_versions (
 version_id TEXT PRIMARY KEY,
 workflow_id TEXT NOT NULL,
 definition_json TEXT NOT NULL,
 created_ts REAL NOT NULL,
 favorite INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX case_versions_workflow ON case_versions(workflow_id, created_ts DESC);
CREATE TABLE case_attempts (
 attempt_id TEXT PRIMARY KEY,
 workflow_id TEXT NOT NULL,
 case_id TEXT NOT NULL,
 version_id TEXT NOT NULL REFERENCES case_versions(version_id),
 batch_id TEXT NOT NULL,
 case_revision TEXT NOT NULL,
 values_json TEXT NOT NULL,
 snapshot_id TEXT UNIQUE REFERENCES snapshots(snapshot_id) ON DELETE SET NULL,
 state TEXT NOT NULL,
 error TEXT,
 created_ts REAL NOT NULL
);
CREATE INDEX case_attempts_workflow ON case_attempts(workflow_id, created_ts DESC);
CREATE UNIQUE INDEX case_attempts_active ON case_attempts(version_id, case_id)
 WHERE state IN ('queued', 'running', 'recovering');
CREATE TABLE case_batches (
 workflow_id TEXT NOT NULL,
 batch_id TEXT NOT NULL,
 request_json TEXT NOT NULL,
 attempts_json TEXT NOT NULL,
 PRIMARY KEY(workflow_id, batch_id)
);
""",
    )
)


MIGRATIONS.append(
    (
        36,
        """
ALTER TABLE case_attempts ADD COLUMN mode TEXT NOT NULL DEFAULT 'full';
CREATE TABLE case_job_witnesses (
 job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
 witness_json TEXT NOT NULL
);
CREATE TABLE case_inherited_nodes (
 snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
 graph_node_id TEXT NOT NULL,
 job_id TEXT NOT NULL,
 source_snapshot_id TEXT NOT NULL,
 source_version_id TEXT NOT NULL,
 origin_snapshot_id TEXT NOT NULL,
 origin_version_id TEXT NOT NULL,
 witness_sha256 TEXT NOT NULL,
 PRIMARY KEY (snapshot_id,graph_node_id),
 FOREIGN KEY (snapshot_id,job_id) REFERENCES snapshot_jobs(snapshot_id,job_id) ON DELETE CASCADE
);
""",
    )
)


MIGRATIONS.append(
    (
        37,
        """
CREATE TABLE workflow_default_case_names (
 workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 name TEXT NOT NULL
);
""",
    )
)


MIGRATIONS.append(
    (
        38,
        """
ALTER TABLE case_attempts ADD COLUMN target_node_id TEXT;
ALTER TABLE case_attempts ADD COLUMN snapshot_published INTEGER NOT NULL DEFAULT 0;
""",
    )
)


MIGRATIONS.append((39, ""))  # Transactional Case data migration.


# V40 — gateway-local per-workflow artifact storage root overrides, keyed by
# (workflow_id, node_id). Deliberately outside workflow recipes (like
# workflow_device_bindings) because filesystem paths belong to each compute
# node's local mounts.
MIGRATIONS.append(
    (
        40,
        """
CREATE TABLE IF NOT EXISTS workflow_artifact_roots (
 workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 node_id TEXT NOT NULL,
 artifact_root TEXT NOT NULL,
 updated_ts REAL NOT NULL,
 PRIMARY KEY (workflow_id, node_id)
);
CREATE TABLE IF NOT EXISTS workflow_artifact_root_revisions (
 workflow_id TEXT PRIMARY KEY REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
""",
    )
)

# V41 — lightweight persisted per-Case IF selection cache, keyed by
# (workflow_id, case_id, node_id). Purely additive: never creates Jobs,
# Runs, or Snapshots, and stays 100% rollback-safe for older releases.
MIGRATIONS.append(
    (
        41,
        """
CREATE TABLE IF NOT EXISTS case_if_selections (
 workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
 case_id TEXT NOT NULL,
 node_id TEXT NOT NULL,
 condition_expr TEXT NOT NULL,
 input_signature TEXT NOT NULL,
 status TEXT NOT NULL,
 result_json TEXT NOT NULL,
 updated_ts REAL NOT NULL,
 PRIMARY KEY (workflow_id, case_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_case_if_selections_wf
 ON case_if_selections(workflow_id, case_id);
""",
    )
)

# V42 — allow multiple traceable case_attempts rows to share one Run
# (snapshots.snapshot_id) when continuing an unrun downstream node in place.
# legacy_alter_table=ON allows rebuilding case_attempts without breaking views
# such as production's case_attempt_revisions during DROP/RENAME.
MIGRATIONS.append(
    (
        42,
        """
PRAGMA legacy_alter_table = ON;
CREATE TABLE case_attempts_v42 (
 attempt_id TEXT PRIMARY KEY,
 workflow_id TEXT NOT NULL,
 case_id TEXT NOT NULL,
 version_id TEXT NOT NULL REFERENCES case_versions(version_id),
 batch_id TEXT NOT NULL,
 case_revision TEXT NOT NULL,
 values_json TEXT NOT NULL,
 snapshot_id TEXT REFERENCES snapshots(snapshot_id) ON DELETE SET NULL,
 state TEXT NOT NULL,
 error TEXT,
 created_ts REAL NOT NULL,
 mode TEXT NOT NULL DEFAULT 'full',
 target_node_id TEXT,
 snapshot_published INTEGER NOT NULL DEFAULT 0
);
INSERT INTO case_attempts_v42 (
 attempt_id, workflow_id, case_id, version_id, batch_id,
 case_revision, values_json, snapshot_id, state, error,
 created_ts, mode, target_node_id, snapshot_published
)
SELECT
 attempt_id, workflow_id, case_id, version_id, batch_id,
 case_revision, values_json, snapshot_id, state, error,
 created_ts, mode, target_node_id, snapshot_published
FROM case_attempts
ORDER BY rowid ASC;
DROP TABLE case_attempts;
ALTER TABLE case_attempts_v42 RENAME TO case_attempts;
PRAGMA legacy_alter_table = OFF;
CREATE INDEX case_attempts_workflow ON case_attempts(workflow_id, created_ts DESC);
CREATE UNIQUE INDEX case_attempts_active ON case_attempts(version_id, case_id)
 WHERE state IN ('queued', 'running', 'recovering');
CREATE INDEX case_attempts_snapshot ON case_attempts(snapshot_id);
""",
    )
)

# V43 — recoverable soft-delete (archival) for workflow Cases. Purely additive:
# archived Cases remain in workflow_cases with archived_ts set, preserving all
# historical case_attempts, snapshots, case_batches, jobs, handles, and unique
# name/position integrity for restore.
MIGRATIONS.append(
    (
        43,
        """
ALTER TABLE workflow_cases ADD COLUMN archived_ts REAL DEFAULT NULL;
CREATE INDEX IF NOT EXISTS idx_workflow_cases_active
 ON workflow_cases(workflow_id, position) WHERE archived_ts IS NULL;
""",
    )
)


async def current_schema_version(conn: aiosqlite.Connection) -> int:
    """Return the DB's applied schema version, or 0 for a fresh database."""

    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return 0
    async with conn.execute("SELECT version FROM schema_version") as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def apply_migrations(conn: aiosqlite.Connection) -> int:
    """Bring the DB up to the latest schema version. Returns the final version."""

    current = await current_schema_version(conn)
    target = MIGRATIONS[-1][0]

    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        if version == 39:
            from hololab.persistence.case_migration import migrate_cases

            await conn.execute("BEGIN IMMEDIATE")
        else:
            await conn.executescript(sql)
        try:
            if version == 39:
                await migrate_cases(conn)
            await conn.execute("DELETE FROM schema_version")
            await conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    return target
