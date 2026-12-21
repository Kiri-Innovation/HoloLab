"""Execute a frozen array binding using the source codec's environment."""

import asyncio
import json
import shlex
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

from hololab.bundled import verified_record
from hololab.content_scope import verify
from hololab.locked_codecs import locked_array_outputs
from hololab.manifest.schema import OutputSpec
from hololab.node.executor import ExecPlan, run_subprocess
from hololab.pack_install import receipt_for
from hololab.package_identity import installed_key
from hololab.protocol import JobDone, JobFailReason, JobStarted


async def execute(runtime, assign, cancel_event, *, workspace_root: Path | None = None):
    binding = assign.logical_array
    operation = binding.operation
    try:
        if set(assign.input_handles) != {operation.input} or assign.shard_element_id:
            raise ValueError("logical array operations require one unsharded input")
        target = runtime._packs[
            installed_key(runtime._packs, assign.algorithm_name, assign.algorithm_version)
        ]
        record = await asyncio.to_thread(verified_record, target.manifest_path)
        if target.origin != "bundled" or target.manifest.array_operation != operation:
            raise ValueError("installed builtin does not implement this logical array operation")
        if assign.code_identity and assign.code_identity.get("sha256") != record["sha256"]:
            raise ValueError("builtin identity differs from the frozen execution plan")
        codec_pack = runtime._packs[
            installed_key(runtime._packs, binding.source_name, binding.source_version)
        ]
        receipt = receipt_for(codec_pack.manifest_path)
        if not receipt or codec_pack.manifest_hash != binding.source_manifest_sha256:
            raise ValueError("source codec algorithm installation differs from the frozen plan")
        await asyncio.to_thread(verify, codec_pack.manifest_path, receipt["identity"])
        offers = await asyncio.to_thread(
            locked_array_outputs, codec_pack.manifest_path, codec_pack.manifest
        )
        if offers.get(binding.source_port) != binding.binding.model_dump(mode="json"):
            raise ValueError("local codec Type Pack lock differs from the frozen plan")
        config = runtime._config
        environment = codec_pack.manifest.runtime.env
        prefix = config.envs.get(environment)
        if not prefix:
            raise ValueError(f"source codec environment {environment!r} is not mapped")
        if codec_pack.manifest.requires is not None:
            from hololab.node.capabilities import enforce

            enforce(await runtime._environment_report(codec_pack.manifest, validate_cached=True))
        inputs = await runtime._resolve_input_handles(assign.input_handles)
        effective_ws = workspace_root if workspace_root is not None else Path(config.workspace_root)
        root = effective_ws / "w" / assign.workflow_id / "j" / assign.job_id
        output = root / operation.output
        root.mkdir(parents=True, exist_ok=True)
        request = dict(
            port=binding.source_port,
            input=inputs[operation.input],
            output=str(output),
            scratch=str(root / "scratch"),
            operation=operation.kind,
            params=assign.params,
            type_ref=binding.binding.type_ref,
            type_identities=binding.binding.model_dump(mode="json")["type_identities"],
        )
        worker = Path(__file__).resolve().parents[1] / "array_worker.py"
        command = shlex.join(["python", "-B", str(worker), str(codec_pack.manifest_path)])
        plan = ExecPlan(
            shell=f"{command} <<'HOLOLAB_ARRAY_REQUEST'\n{json.dumps(request)}\nHOLOLAB_ARRAY_REQUEST",
            conda_bin=config.conda_bin,
            conda_prefix=prefix,
            working_dir=root,
            cached_env=runtime._env_cache.get(prefix),
            extra_env=config.cache_env() or None,
            resource_job={"job_id": assign.job_id, "job_name": assign.algorithm_name},
        )
        async with AsyncExitStack() as stack:
            if runtime._exec_semaphore is not None:
                await stack.enter_async_context(runtime._exec_semaphore)
                plan.cpu_mask = await runtime._acquire_cpu_slot()
                stack.callback(runtime._release_cpu_slot, plan.cpu_mask)
            result = await run_subprocess(
                plan,
                on_log=lambda *_: None,
                on_progress=lambda *_: None,
                cancel_event=cancel_event,
                on_started=lambda pid: runtime._send(
                    "job_started", JobStarted(job_id=assign.job_id, pid=pid)
                ),
            )
        if result.cancelled:
            await runtime._send_job_fail(
                assign.job_id, JobFailReason.CANCELLED, message="logical array operation cancelled"
            )
            return
        if result.exit_code:
            await runtime._send_job_fail(
                assign.job_id,
                JobFailReason.ALGO_ERROR,
                exit_code=result.exit_code,
                message="\n".join(result.stderr_tail[-20:]) or "logical array worker failed",
            )
            return
        spec = OutputSpec(tags=binding.output_tags, storage=binding.output_storage)
        projected = replace(
            target,
            manifest=target.manifest.model_copy(update={"outputs": {operation.output: spec}}),
        )
        handles = await runtime._register_output_handles(
            projected, assign.job_id, {operation.output: str(output)}, validated=True
        )
        await runtime._send("job_done", JobDone(job_id=assign.job_id, output_handles=handles))
    except Exception as exc:
        await runtime._send_job_fail(
            assign.job_id, JobFailReason.USER_ERROR, message=f"logical array operation: {exc}"
        )
