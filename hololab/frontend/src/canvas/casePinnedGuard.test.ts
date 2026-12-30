import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import {
  parsePinnedIdentityDropRisk,
  submitCaseNodeWithPinnedGuard,
} from "./Cases";

describe("Cases pinned_identity_drop_risk guard", () => {
  it("parses FastAPI-wrapped 409 pinned_identity_drop_risk detail", () => {
    const err = new ApiError(409, {
      detail: {
        code: "pinned_identity_drop_risk",
        base_version_id: "v103-sha",
        affected_case_count: 9,
      },
    });
    expect(parsePinnedIdentityDropRisk(err)).toEqual({
      baseVersionId: "v103-sha",
      affectedCaseCount: 9,
    });
    expect(parsePinnedIdentityDropRisk(new ApiError(409, { detail: "other" }))).toBeNull();
    expect(parsePinnedIdentityDropRisk(new Error("boom"))).toBeNull();
  });

  it("sends reuse_pinned_head_if_unchanged=true by default", async () => {
    const submit = vi.fn().mockResolvedValue({ batch_id: "b1", attempts: [] });
    const confirm = vi.fn();
    const res = await submitCaseNodeWithPinnedGuard({
      endpoint: "/api/workflows/w/cases/c/nodes/n/run",
      batchId: "b1",
      caseRevision: "4",
      submit,
      confirmKeepHistory: confirm,
      nextBatchId: () => "b2",
    });
    expect(res).toEqual({
      cancelled: false,
      batchId: "b1",
      submitted: { batch_id: "b1", attempts: [] },
    });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith("/api/workflows/w/cases/c/nodes/n/run", {
      batch_id: "b1",
      case_revision: "4",
      reuse_pinned_head_if_unchanged: true,
    });
    expect(confirm).not.toHaveBeenCalled();
  });

  it("retries with inherit_unrun_identities_from_version_id and preserve_unrun_sibling_identities on confirm", async () => {
    const submit = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(409, {
          detail: {
            code: "pinned_identity_drop_risk",
            base_version_id: "v103-sha",
            affected_case_count: 9,
          },
        }),
      )
      .mockResolvedValueOnce({
        batch_id: "b-retry",
        attempts: [{ case_id: "c", attempt_id: "a1" }],
      });
    const confirm = vi.fn().mockReturnValue(true);
    const onRetryBatch = vi.fn();

    const res = await submitCaseNodeWithPinnedGuard({
      endpoint: "/api/workflows/w/cases/c/nodes/n/run",
      batchId: "b1",
      caseRevision: 4,
      submit,
      confirmKeepHistory: confirm,
      nextBatchId: () => "b-retry",
      onRetryBatch,
    });

    expect(confirm).toHaveBeenCalledWith({ baseVersionId: "v103-sha", affectedCaseCount: 9 });
    expect(onRetryBatch).toHaveBeenCalledWith("b-retry");
    expect(submit).toHaveBeenNthCalledWith(2, "/api/workflows/w/cases/c/nodes/n/run", {
      batch_id: "b-retry",
      case_revision: 4,
      inherit_unrun_identities_from_version_id: "v103-sha",
      preserve_unrun_sibling_identities: true,
    });
    expect(res).toEqual({
      cancelled: false,
      batchId: "b-retry",
      submitted: { batch_id: "b-retry", attempts: [{ case_id: "c", attempt_id: "a1" }] },
    });
  });

  it("cancels cleanly without retrying when user declines confirmation", async () => {
    const submit = vi.fn().mockRejectedValueOnce(
      new ApiError(409, {
        detail: {
          code: "pinned_identity_drop_risk",
          base_version_id: "v103-sha",
          affected_case_count: 9,
        },
      }),
    );
    const confirm = vi.fn().mockReturnValue(false);
    const onRetryBatch = vi.fn();

    const res = await submitCaseNodeWithPinnedGuard({
      endpoint: "/api/workflows/w/cases/c/nodes/n/run",
      batchId: "b1",
      caseRevision: "4",
      submit,
      confirmKeepHistory: confirm,
      nextBatchId: () => "b-retry",
      onRetryBatch,
    });

    expect(res).toEqual({ cancelled: true });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(onRetryBatch).not.toHaveBeenCalled();
  });

  it("rethrows unrelated ApiError without prompting confirmation", async () => {
    const err = new ApiError(409, { detail: "Workflow draft changed." });
    const submit = vi.fn().mockRejectedValueOnce(err);
    const confirm = vi.fn();

    await expect(
      submitCaseNodeWithPinnedGuard({
        endpoint: "/api/workflows/w/cases/c/nodes/n/run",
        batchId: "b1",
        caseRevision: "4",
        submit,
        confirmKeepHistory: confirm,
        nextBatchId: () => "b-retry",
      }),
    ).rejects.toBe(err);
    expect(confirm).not.toHaveBeenCalled();
  });
});
