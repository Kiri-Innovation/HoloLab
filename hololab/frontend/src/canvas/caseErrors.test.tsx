import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ApiError } from "../api";
import { NetworkError } from "../net";
import {
  classifyCaseError,
  formatCaseError,
  isCaseHttpDegraded,
  isSyncNoticeSuppressedWhileOffline,
  makeCaseActionNotice,
  makeCaseSyncNotice,
  selectVisibleCaseNotice,
  shouldSuppressBackgroundSyncError,
} from "./caseErrors";
import { caseApi, CaseErrorBanner } from "./Cases";
import { WorkflowToolbar } from "./WorkflowToolbar";

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

describe("caseErrors classification and formatting", () => {
  it("never leaks raw TypeError / Failed to fetch into formatted Chinese messages", () => {
    const raw = new TypeError("Failed to fetch");
    const offlineAction = formatCaseError(raw, "save", { connected: false });
    const onlineAction = formatCaseError(raw, "create", { connected: true });
    const onlineSync = formatCaseError(raw, "load", { connected: true });

    for (const msg of [offlineAction, onlineAction, onlineSync]) {
      expect(msg).not.toMatch(/TypeError|Failed to fetch/i);
    }
    expect(offlineAction).toContain("保存 Case 值失败");
    expect(offlineAction).toContain("断开连接");
    expect(onlineAction).toContain("创建 Case 失败");
    expect(onlineAction).toContain("HTTP");
    expect(onlineSync).toContain("实时通道已连接");
    expect(onlineSync).toContain("HTTP 接口无响应");
  });

  it("formats 4xx permission/conflict/validation and 5xx errors with concrete details", () => {
    const forbidden = formatCaseError(new ApiError(403, { detail: "missing operator token" }), "run");
    expect(forbidden).toContain("权限或认证不足");
    expect(forbidden).toContain("HTTP 403");
    expect(forbidden).toContain("missing operator token");

    const conflict = formatCaseError(new ApiError(409, { detail: "case revision mismatch" }), "save");
    expect(conflict).toContain("冲突");
    expect(conflict).toContain("HTTP 409");
    expect(conflict).toContain("case revision mismatch");

    const validation = formatCaseError(
      new ApiError(422, { detail: [{ loc: ["body", "name"], msg: "String should have at least 1 character" }] }),
      "rename",
    );
    expect(validation).toContain("重命名 Case 失败");
    expect(validation).toContain("HTTP 422");
    expect(validation).toContain("name: String should have at least 1 character");

    const server500 = formatCaseError(new ApiError(500, { detail: "sqlite locked" }), "load");
    expect(server500).toContain("服务端异常");
    expect(server500).toContain("HTTP 500");
    expect(server500).toContain("sqlite locked");
  });

  it("suppresses background transport and proxy 502/503/504 errors only while disconnected", () => {
    const fetchErr = new TypeError("Failed to fetch");
    const netErr = new NetworkError("network unreachable after 3 attempts", { status: null, attempts: 3 });
    const proxy503 = new NetworkError("HTTP 503 after 3 attempts", { status: 503, attempts: 3 });
    const app500 = new ApiError(500, { detail: "boom" });
    const auth403 = new ApiError(403, { detail: "denied" });
    const abortErr = new DOMException("Aborted", "AbortError");

    // Disconnected: transport & proxy 502/503/504 suppressed; 500 & 403 stay visible.
    expect(shouldSuppressBackgroundSyncError(fetchErr, false)).toBe(true);
    expect(shouldSuppressBackgroundSyncError(netErr, false)).toBe(true);
    expect(shouldSuppressBackgroundSyncError(proxy503, false)).toBe(true);
    expect(shouldSuppressBackgroundSyncError(app500, false)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(auth403, false)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(abortErr, true)).toBe(true);

    // Connected (WS up, HTTP independently failing): NOTHING except AbortError is suppressed.
    expect(shouldSuppressBackgroundSyncError(fetchErr, true)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(netErr, true)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(proxy503, true)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(app500, true)).toBe(false);
    expect(shouldSuppressBackgroundSyncError(auth403, true)).toBe(false);
  });

  it("distinguishes action errors from background sync errors and marks HTTP degradation accurately", () => {
    const syncTransport = makeCaseSyncNotice(
      new NetworkError("network unreachable after 3 attempts", { status: null, attempts: 3 }),
      "cases",
      true,
    );
    expect(syncTransport).not.toBeNull();
    expect(syncTransport?.retryable).toBe(true);
    expect(isCaseHttpDegraded(syncTransport, true)).toBe(true);

    // If WS later disconnects, the transport sync notice is suppressed in favor of top connecting…
    expect(isSyncNoticeSuppressedWhileOffline(syncTransport, false)).toBe(true);
    expect(selectVisibleCaseNotice(null, syncTransport, false)).toBeNull();
    expect(isCaseHttpDegraded(syncTransport, false)).toBe(false);

    // Action error remains visible even when WS is disconnected and takes precedence over sync notice.
    const actionErr = makeCaseActionNotice(new TypeError("Failed to fetch"), "save", false);
    expect(selectVisibleCaseNotice(actionErr, syncTransport, false)).toBe(actionErr);
    expect(selectVisibleCaseNotice(actionErr, null, true)).toBe(actionErr);

    // 4xx client error on sync stays visible even while offline, and does NOT flag HTTP transport degradation.
    const sync403 = makeCaseSyncNotice(new ApiError(403, { detail: "forbidden" }), "cases", false);
    expect(sync403).not.toBeNull();
    expect(selectVisibleCaseNotice(null, sync403, false)).toBe(sync403);
    expect(isCaseHttpDegraded(sync403, true)).toBe(false);
  });

  it("classifies raw stringified TypeError gracefully if ever passed through setError", () => {
    expect(classifyCaseError("TypeError: Failed to fetch").kind).toBe("transport");
    expect(formatCaseError("TypeError: Failed to fetch", "save", { connected: false })).not.toContain("TypeError");
  });
});

describe("caseApi resilience and write safety", () => {
  it("retries idempotent GET on transient transport failure and recovers", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ cases: [], versions: [], attempts: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    globalThis.fetch = fetchMock;

    const result = await caseApi<{ cases: unknown[] }>("wf-1", "", "GET", undefined, {
      retries: 3,
      baseDelayMs: 1,
      maxDelayMs: 5,
    });
    expect(result.cases).toEqual([]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("never auto-retries non-idempotent POST/PUT/PATCH writes on network error or HTTP 503", async () => {
    for (const method of ["POST", "PUT", "PATCH"] as const) {
      const netFail = vi.fn<typeof fetch>().mockRejectedValue(new TypeError("Failed to fetch"));
      globalThis.fetch = netFail;
      await expect(
        caseApi("wf-1", "/batches", method, { batch_id: "b1" }, { baseDelayMs: 1, maxDelayMs: 5 }),
      ).rejects.toThrow();
      expect(netFail).toHaveBeenCalledTimes(1);

      const server503 = vi
        .fn<typeof fetch>()
        .mockResolvedValue(new Response(JSON.stringify({ detail: "busy" }), { status: 503 }));
      globalThis.fetch = server503;
      await expect(
        caseApi("wf-1", "/batches", method, { batch_id: "b1" }, { baseDelayMs: 1, maxDelayMs: 5 }),
      ).rejects.toBeInstanceOf(ApiError);
      expect(server503).toHaveBeenCalledTimes(1);
    }
  });
});

describe("CaseErrorBanner & WorkflowToolbar rendering", () => {
  it("renders nothing when notice is null and renders actionable alert when present", () => {
    expect(renderToStaticMarkup(<CaseErrorBanner notice={null} />)).toBe("");

    const syncNotice = makeCaseSyncNotice(
      new NetworkError("network unreachable after 3 attempts", { status: null, attempts: 3 }),
      "cases",
      true,
    );
    const syncHtml = renderToStaticMarkup(
      <CaseErrorBanner notice={syncNotice} onRetry={() => {}} onDismiss={() => {}} />,
    );
    expect(syncHtml).toContain('role="alert"');
    expect(syncHtml).toContain('data-severity="warning"');
    expect(syncHtml).toContain("重试");
    expect(syncHtml).not.toContain("TypeError");

    const actionNotice = makeCaseActionNotice(new ApiError(409, { detail: "duplicate name" }), "create", true);
    const actionHtml = renderToStaticMarkup(
      <CaseErrorBanner notice={actionNotice} onDismiss={() => {}} />,
    );
    expect(actionHtml).toContain('data-severity="error"');
    expect(actionHtml).toContain("duplicate name");
    expect(actionHtml).not.toContain('class="hl-case-alert-btn"');
  });

  it("renders connecting…, degraded HTTP warning, and connected states distinctly in WorkflowToolbar", () => {
    const baseProps = {
      workflowId: null,
      name: "K4DCamArray",
      nodeCount: 2,
      running: false,
      summary: null,
      onNameChange: () => {},
      onRun: async () => {},
      onExitToGallery: () => {},
      saveStatus: "saved" as const,
      onSaveRetry: async () => {},
    };

    const offlineHtml = renderToStaticMarkup(<WorkflowToolbar {...baseProps} connected={false} httpDegraded={false} />);
    expect(offlineHtml).toContain('data-connection-state="connecting"');
    expect(offlineHtml).toContain("connecting…");

    const degradedHtml = renderToStaticMarkup(<WorkflowToolbar {...baseProps} connected={true} httpDegraded={true} />);
    expect(degradedHtml).toContain('data-connection-state="degraded"');
    expect(degradedHtml).toContain("HTTP 异常");
    expect(degradedHtml).not.toContain(">connected<");

    const healthyHtml = renderToStaticMarkup(<WorkflowToolbar {...baseProps} connected={true} httpDegraded={false} />);
    expect(healthyHtml).toContain('data-connection-state="connected"');
    expect(healthyHtml).toContain("connected");
  });
});
