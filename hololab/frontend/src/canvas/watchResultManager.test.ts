import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import type {
  FlopsWaitBridge,
  FlopsWaitForTaskParams,
  FlopsWaitForTaskResult,
} from "../flops";
import {
  WatchResultManager,
  buildRegistrationPayload,
  safeNotificationUrl,
  sanitizeIdentifier,
  sanitizePlainText,
  type BackendWaitSummary,
  type RegisterBackendWaitRequest,
  type RegisterBackendWaitResponse,
  type WatchTarget,
} from "./watchResultManager";

function makeTarget(overrides: Partial<WatchTarget> = {}): WatchTarget {
  return {
    jobId: "7f6248ac-be3c-4b4b-9cd3-18dd20a2051b",
    graphNodeId: "stg-train-1",
    displayName: "stg-train",
    algorithmName: "kiri/stg-train",
    algorithmVersion: "0.4.0",
    workflowId: "wf-demo",
    workflowName: "Demo Pipeline",
    snapshotId: "snap-1",
    computeNodeId: "kiri4090",
    state: "running",
    ...overrides,
  };
}

function makeSummary(
  overrides: Partial<BackendWaitSummary> = {},
): BackendWaitSummary {
  return {
    local_id: "hlbw_1",
    job_id: "7f6248ac-be3c-4b4b-9cd3-18dd20a2051b",
    wait_id: "xw_backend_1",
    state: "active",
    lease_expires_at: "2026-12-07T10:10:00Z",
    max_deadline: "2026-12-08T10:00:00Z",
    terminal_outcome: null,
    seal_mode: "sealed",
    ...overrides,
  };
}

function createMockBridge(
  opts: {
    waitNotificationVersion?: number;
    sealPubkey?: string;
  } = {},
) {
  const waitForTask = vi.fn<
    (p: FlopsWaitForTaskParams) => Promise<FlopsWaitForTaskResult>
  >(async () => ({
    success: true,
    mode: "backend",
    waitId: "xw_backend_1",
    claimCode: "fxc_one_time_claim",
    claimExpiresAt: "2026-12-07T10:10:00Z",
    endpoint: "https://flops.xenotech.studio/api/external-waits",
    ...(opts.sealPubkey ? { notificationSealPubkey: opts.sealPubkey } : {}),
  }));
  const bridge: FlopsWaitBridge = {
    waitNotificationVersion: opts.waitNotificationVersion,
    waitForTask,
  };
  return { bridge, waitForTask };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("watchResultManager backend-mode helpers", () => {
  it("builds backend-mode registration payload and respects waitNotificationVersion", () => {
    const target = makeTarget();
    const withoutNotif = buildRegistrationPayload(target, {
      requestId: "req_1",
      allowNotification: false,
    });
    expect(withoutNotif.schemaVersion).toBe(1);
    expect(withoutNotif.mode).toBe("backend");
    expect(withoutNotif.notification).toBeUndefined();

    const withNotif = buildRegistrationPayload(target, {
      requestId: "req_2",
      allowNotification: true,
      location: {
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      },
    });
    expect(withNotif.mode).toBe("backend");
    expect(withNotif.notification?.title).toContain("stg-train");
    expect(withNotif.notification?.agentText).toContain(
      `hololab://job/${target.jobId}`,
    );
    expect(withNotif.notification?.url).toBe(
      "https://hololab.example/w/wf-demo",
    );
  });

  it("enforces CoBrowser notification.url security rules", () => {
    expect(
      safeNotificationUrl("/w/wf-1", {
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
    ).toBe("https://hololab.example/w/wf-1");
    expect(
      safeNotificationUrl("/w/wf-1", {
        origin: "http://127.0.0.1:8828",
        protocol: "http:",
        hostname: "127.0.0.1",
      }),
    ).toBe("http://127.0.0.1:8828/w/wf-1");
    expect(
      safeNotificationUrl("/w/wf-1", {
        origin: "http://10.60.34.2:8828",
        protocol: "http:",
        hostname: "10.60.34.2",
      }),
    ).toBeUndefined();
    expect(
      safeNotificationUrl("https://evil.example/x", {
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
    ).toBeUndefined();
  });

  it("sanitizes control/bidi chars and identifiers", () => {
    expect(sanitizePlainText("hello\u202E\n\tworld\u0007", 50)).toBe(
      "hello world",
    );
    expect(sanitizeIdentifier("job:123/abc!@#", 64)).toMatch(
      /^[A-Za-z0-9_-]{1,64}$/,
    );
  });
});

describe("WatchResultManager backend handoff lifecycle", () => {
  it("authorizes backend mode once, hands claim to HoloLab backend, and blocks duplicate clicks", async () => {
    const pubkey = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
    const { bridge, waitForTask } = createMockBridge({
      waitNotificationVersion: 1,
      sealPubkey: pubkey,
    });
    const registerBackendWait = vi.fn<
      (body: RegisterBackendWaitRequest) => Promise<RegisterBackendWaitResponse>
    >(async () => ({ status: 200, wait: makeSummary() }));
    const notify = vi.fn();

    const manager = new WatchResultManager({
      getBridge: () => bridge,
      getLocation: () => ({
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
      registerBackendWait,
      listBackendWaits: vi.fn(async () => []),
      notify,
      generateId: () => "id1",
    });

    const target = makeTarget();
    const p1 = manager.startWatch(target);
    const p2 = manager.startWatch(target);
    expect(await p1).toBe(true);
    expect(await p2).toBe(false);
    expect(waitForTask).toHaveBeenCalledTimes(1);
    expect(waitForTask.mock.calls[0][0].mode).toBe("backend");

    expect(registerBackendWait).toHaveBeenCalledTimes(1);
    expect(registerBackendWait.mock.calls[0][0]).toMatchObject({
      job_id: target.jobId,
      endpoint: "https://flops.xenotech.studio/api/external-waits",
      claim_code: "fxc_one_time_claim",
      notification_seal_pubkey: pubkey,
      allow_notification: true,
      site_origin: "https://hololab.example",
    });
    expect(manager.getSnapshot(target.jobId).status).toBe("watching");

    // Clicking again while watching must not prompt CoBrowser again.
    expect(await manager.startWatch(target)).toBe(false);
    expect(waitForTask).toHaveBeenCalledTimes(1);
  });

  it("hydrates active backend waits via syncJob so refreshed tabs prevent duplicate authorization", async () => {
    const { bridge, waitForTask } = createMockBridge();
    const listBackendWaits = vi.fn(async () => [makeSummary()]);
    const manager = new WatchResultManager({
      getBridge: () => bridge,
      getLocation: () => ({
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
      listBackendWaits,
      registerBackendWait: vi.fn(),
      notify: vi.fn(),
    });

    const target = makeTarget();
    await manager.syncJob(target.jobId);
    expect(manager.getSnapshot(target.jobId).status).toBe("watching");
    expect(await manager.startWatch(target)).toBe(false);
    expect(waitForTask).not.toHaveBeenCalled();
  });

  it("handles authorization decline/failure cleanly and generates fresh requestId on retry", async () => {
    const { bridge, waitForTask } = createMockBridge();
    waitForTask
      .mockResolvedValueOnce({ success: false, reason: "declined" })
      .mockResolvedValueOnce({ success: false, reason: "no_conversation" });
    const registerBackendWait = vi.fn();
    const notify = vi.fn();
    let seq = 0;

    const manager = new WatchResultManager({
      getBridge: () => bridge,
      getLocation: () => ({
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
      registerBackendWait,
      listBackendWaits: vi.fn(async () => []),
      notify,
      generateId: () => `r${++seq}`,
    });

    const target = makeTarget();
    expect(await manager.startWatch(target)).toBe(false);
    expect(manager.getSnapshot(target.jobId).status).toBe("idle");
    expect(await manager.startWatch(target)).toBe(false);
    expect(registerBackendWait).not.toHaveBeenCalled();
    expect(waitForTask.mock.calls[0][0].requestId).not.toBe(
      waitForTask.mock.calls[1][0].requestId,
    );
    expect(notify).toHaveBeenLastCalledWith(
      expect.objectContaining({ tone: "error" }),
    );
  });

  it("handles backend 409 conflict by reflecting existing active wait and resets on 502/400 failure", async () => {
    const { bridge } = createMockBridge();
    const registerBackendWait = vi
      .fn<
        (body: RegisterBackendWaitRequest) => Promise<RegisterBackendWaitResponse>
      >()
      .mockRejectedValueOnce(new ApiError(502, { detail: "Flops register failed" }))
      .mockRejectedValueOnce(
        new ApiError(409, {
          detail: {
            message: "an active Flops wait already exists for this job",
            wait: makeSummary({ wait_id: "xw_existing" }),
          },
        }),
      );
    const notify = vi.fn();

    const manager = new WatchResultManager({
      getBridge: () => bridge,
      getLocation: () => ({
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
      registerBackendWait,
      listBackendWaits: vi.fn(async () => []),
      notify,
    });

    const target = makeTarget();
    // 502 resets to idle and surfaces error honestly.
    expect(await manager.startWatch(target)).toBe(false);
    expect(manager.getSnapshot(target.jobId).status).toBe("idle");
    expect(notify).toHaveBeenLastCalledWith(
      expect.objectContaining({ tone: "error" }),
    );

    // 409 reflects existing active wait without pretending a new wait was created.
    expect(await manager.startWatch(target)).toBe(false);
    expect(manager.getSnapshot(target.jobId)).toMatchObject({
      status: "watching",
      waitId: "xw_existing",
    });
  });

  it("handles 202 claiming response truthfully without crashing", async () => {
    const { bridge } = createMockBridge();
    const registerBackendWait = vi.fn(async () => ({
      status: 202,
      wait: makeSummary({ state: "claiming", wait_id: null }),
    }));
    const notify = vi.fn();

    const manager = new WatchResultManager({
      getBridge: () => bridge,
      getLocation: () => ({
        origin: "https://hololab.example",
        protocol: "https:",
        hostname: "hololab.example",
      }),
      registerBackendWait,
      listBackendWaits: vi.fn(async () => []),
      notify,
    });

    expect(await manager.startWatch(makeTarget())).toBe(true);
    expect(manager.getSnapshot(makeTarget().jobId)).toMatchObject({
      status: "watching",
      backendState: "claiming",
    });
    expect(notify).toHaveBeenLastCalledWith(
      expect.objectContaining({ message: expect.stringContaining("重试登记") }),
    );
  });
});
