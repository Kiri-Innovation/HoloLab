// Backend-mode CoBrowser task watcher client for running HoloLab nodes.
//
// Lifecycle
// ---------
// 1. User clicks the top-right "Watch for result" icon button on a running node.
// 2. Inside the click gesture, the page calls ``window.flops.waitForTask`` with
//    ``mode: "backend"`` so CoBrowser shows its per-action confirmation card.
// 3. On user approval, CoBrowser returns ``{ endpoint, claimCode, waitId,
//    claimExpiresAt, notificationSealPubkey? }``.
// 4. The browser immediately hands that one-time claim off to HoloLab's backend
//    via ``POST /api/flops-waits/register`` and discards ``claimCode``.
// 5. From that point on, HoloLab's backend owns ``POST {endpoint}/register``,
//    lease auto-renewal (``heartbeat``), HPKE sealing for protected sessions,
//    real job terminal monitoring, and ``complete`` delivery — completely
//    independent of whether this browser tab stays open or closes.

import { ApiError } from "../api";
import {
  type FlopsWaitBridge,
  type FlopsWaitForTaskParams,
  type FlopsWaitNotificationInput,
} from "../flops";
import { newId } from "../newId";
import { showToast, type ToastNotice } from "../ui/Toast";

export const WATCHABLE_JOB_STATES = new Set([
  "pending",
  "assigned",
  "running",
  "orphaned",
]);

export const TERMINAL_JOB_STATES = new Set([
  "done",
  "failed",
  "cancelled",
  "interrupted",
]);

const ACTIVE_BACKEND_STATES = new Set(["claiming", "active", "completing"]);

const DEFAULT_LEASE_SECONDS = 180;
const DEFAULT_MAX_DURATION_SECONDS = 86_400; // 24h spec upper bound for GPU jobs

export interface WatchTarget {
  jobId: string;
  graphNodeId: string;
  displayName: string;
  algorithmName: string;
  algorithmVersion: string;
  workflowId: string | null;
  workflowName: string;
  snapshotId?: string | null;
  computeNodeId?: string | null;
  state: string;
}

export type WatchStatus = "idle" | "requesting" | "registering" | "watching";

export interface BackendWaitSummary {
  local_id: string;
  job_id: string;
  wait_id: string | null;
  state: string;
  lease_expires_at: string | null;
  max_deadline: string | null;
  terminal_outcome: string | null;
  terminal_job_state?: string | null;
  seal_mode?: string;
  last_error?: string | null;
  duplicate?: boolean;
}

export interface WatchEntrySnapshot {
  status: WatchStatus;
  backendState?: string;
  waitId?: string;
  leaseExpiresAt?: string;
}

export interface RegisterBackendWaitRequest {
  job_id: string;
  endpoint: string;
  claim_code: string;
  claim_expires_at?: string | null;
  wait_id?: string | null;
  notification_seal_pubkey?: string | null;
  allow_notification: boolean;
  site_origin: string;
  graph_node_id: string;
  display_name: string;
  workflow_id: string | null;
  workflow_name: string;
}

export interface RegisterBackendWaitResponse {
  status: number;
  wait: BackendWaitSummary;
}

const IDLE_SNAPSHOT: WatchEntrySnapshot = Object.freeze({ status: "idle" });

export function isWatchableJobState(state: string | undefined): boolean {
  return !!state && WATCHABLE_JOB_STATES.has(state);
}

export function isTerminalJobState(state: string | undefined): boolean {
  return !!state && TERMINAL_JOB_STATES.has(state);
}

export function isRealJobId(jobId: string | undefined | null): jobId is string {
  return (
    typeof jobId === "string" &&
    jobId.trim().length > 0 &&
    !jobId.startsWith("pending:")
  );
}

function truncateCodePoints(text: string, maxLen: number): string {
  if (maxLen <= 0) return "";
  const chars = Array.from(text);
  if (chars.length <= maxLen) return text;
  if (maxLen === 1) return chars[0];
  return `${chars.slice(0, maxLen - 1).join("")}…`;
}

/** Strips Unicode Cc/Cf control and bidi formatting characters and collapses
 * whitespace into single spaces for title / subtitle / agentText fields. */
export function sanitizePlainText(text: string, maxLen: number): string {
  const cleaned = text
    .replace(/[\r\n\t]+/g, " ")
    .replace(/\p{Cc}|\p{Cf}/gu, "")
    .replace(/\s+/g, " ")
    .trim();
  return truncateCodePoints(cleaned, maxLen);
}

/** Confirmation-card description allows newlines and tabs per CoBrowser spec,
 * while stripping all other Unicode Cc/Cf characters. */
export function sanitizeDescription(text: string, maxLen = 1000): string {
  const cleaned = text
    .replace(/\r\n?/g, "\n")
    .replace(/[^\n\t\P{Cc}]|\p{Cf}/gu, "")
    .trim();
  return truncateCodePoints(cleaned, maxLen);
}

/** Ensures identifier matches ^[A-Za-z0-9_-]{1,64}$ (or empty string if invalid). */
export function sanitizeIdentifier(raw: string, maxLen = 64): string {
  const limit = Math.max(1, Math.min(64, maxLen));
  const cleaned = raw.replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^_+|_+$/g, "");
  return cleaned.slice(0, limit);
}

function isLoopbackHost(hostname: string): boolean {
  const host = hostname.toLowerCase();
  return (
    host === "localhost" ||
    host === "127.0.0.1" ||
    host === "::1" ||
    host === "[::1]"
  );
}

/** Validates notification.url against CoBrowser rules:
 * strict same-origin absolute https:// URL (or http:// on loopback),
 * no credentials, no backslashes, printable ASCII only, <= 2048 chars. */
export function safeNotificationUrl(
  path: string,
  loc: Pick<Location, "origin" | "protocol" | "hostname"> | null | undefined,
): string | undefined {
  if (!loc || !loc.origin || loc.origin === "null") return undefined;
  const protocolOk =
    loc.protocol === "https:" ||
    (loc.protocol === "http:" && isLoopbackHost(loc.hostname));
  if (!protocolOk) return undefined;
  try {
    const resolved = new URL(path, loc.origin);
    if (resolved.origin !== loc.origin) return undefined;
    if (resolved.username || resolved.password) return undefined;
    const href = resolved.toString();
    if (
      href.length > 2048 ||
      href.includes("\\") ||
      !/^[\x20-\x7E]+$/.test(href)
    ) {
      return undefined;
    }
    return href;
  } catch {
    return undefined;
  }
}

function shortId(id: string): string {
  return id.length > 12 ? id.slice(0, 8) : id;
}

function workflowUrlPath(workflowId: string | null): string | null {
  return workflowId ? `/w/${encodeURIComponent(workflowId)}` : null;
}

export function buildRegistrationPayload(
  target: WatchTarget,
  opts: {
    requestId: string;
    allowNotification: boolean;
    location?: Pick<Location, "origin" | "protocol" | "hostname"> | null;
  },
): FlopsWaitForTaskParams {
  const label = target.displayName || target.algorithmName || target.graphNodeId;
  const algoSpec = target.algorithmVersion
    ? `${target.algorithmName}@${target.algorithmVersion}`
    : target.algorithmName;
  const wfLabel = target.workflowName || target.workflowId || "workflow";
  const jobRef = `hololab://job/${target.jobId}`;
  const resolvePath = `/api/resolve?ref=${encodeURIComponent(jobRef)}`;

  const title = sanitizePlainText(`Watch ${label}`, 120) || "Watch HoloLab node";
  const descLines = [
    `Node: ${label} (${algoSpec}, id=${target.graphNodeId})`,
    `Workflow: ${wfLabel}`,
    `Job: ${target.jobId} (current state: ${target.state})`,
    "HoloLab backend will renew the wait and report the node's real terminal result even after this page closes.",
  ];
  const req: FlopsWaitForTaskParams = {
    schemaVersion: 1,
    mode: "backend",
    requestId: opts.requestId,
    title,
    description: sanitizeDescription(descLines.join("\n"), 1000),
    leaseSeconds: DEFAULT_LEASE_SECONDS,
    maxDurationSeconds: DEFAULT_MAX_DURATION_SECONDS,
  };

  if (opts.allowNotification) {
    const path = workflowUrlPath(target.workflowId);
    const url = path ? safeNotificationUrl(path, opts.location) : undefined;
    const notification: FlopsWaitNotificationInput = {
      title: sanitizePlainText(`Watching HoloLab node: ${label}`, 120),
      subtitle: sanitizePlainText(
        `${wfLabel} · ${target.graphNodeId} · job ${shortId(target.jobId)}`,
        240,
      ),
      agentText: sanitizePlainText(
        `HoloLab backend is watching node ${label} (${algoSpec}, graph_node=${target.graphNodeId}) in workflow ${wfLabel}. Current state: ${target.state}. Job: ${jobRef}. Resolve: GET ${resolvePath}.`,
        600,
      ),
      ...(url ? { url } : {}),
    };
    req.notification = notification;
  }

  return req;
}

export function humanizeWaitFailureReason(
  reason: string | undefined,
  retryAfterMs?: number,
): string {
  switch (reason) {
    case "declined":
      return "已取消等待结果";
    case "cancelled":
      return "确认前页面或对话已切换，等待未登记";
    case "timeout":
      return "等待确认超时，未登记";
    case "busy": {
      const waitSec = retryAfterMs ? Math.ceil(retryAfterMs / 1000) : null;
      return waitSec
        ? `当前已有待确认请求或触发限流，请约 ${waitSec}s 后重试`
        : "当前已有待确认请求或触发限流，请稍后重试";
    }
    case "no_conversation":
      return "当前标签页未绑定 Flops 对话，无法登记等待";
    case "quota":
      return "已达到当前对话或账号的并发等待上限";
    case "invalid_params":
      return "等待请求参数无效，未登记";
    case "unsupported_mode":
      return "当前 CoBrowser 不支持后端等待模式";
    case "request_conflict":
      return "等待请求标识冲突，请重试";
    case "payload_too_large":
      return "等待请求内容超出大小限制";
    case "forbidden":
      return "当前页面上下文不允许登记等待";
    case "unavailable":
      return "Flops 等待服务暂不可用，请稍后重试";
    default:
      return reason ? `无法登记等待（${reason}）` : "无法登记等待";
  }
}

export interface WatchResultManagerDeps {
  getBridge?: () => FlopsWaitBridge | null;
  getLocation?: () => Pick<Location, "origin" | "protocol" | "hostname"> | null;
  registerBackendWait?: (
    body: RegisterBackendWaitRequest,
  ) => Promise<RegisterBackendWaitResponse>;
  listBackendWaits?: (jobId: string) => Promise<BackendWaitSummary[]>;
  notify?: (notice: ToastNotice) => void;
  generateId?: () => string;
}

function defaultGetBridge(): FlopsWaitBridge | null {
  if (typeof window === "undefined") return null;
  const f = window.flops;
  if (!f || typeof f.waitForTask !== "function") {
    return null;
  }
  return {
    waitNotificationVersion: f.waitNotificationVersion,
    waitEncryptedNotificationVersion: f.waitEncryptedNotificationVersion,
    waitBackendSealedNotificationVersion:
      f.waitBackendSealedNotificationVersion,
    waitForTask: (params) => f.waitForTask!(params),
  };
}

function defaultGetLocation(): Pick<
  Location,
  "origin" | "protocol" | "hostname"
> | null {
  return typeof window === "undefined" ? null : window.location;
}

async function defaultRegisterBackendWait(
  body: RegisterBackendWaitRequest,
): Promise<RegisterBackendWaitResponse> {
  const res = await fetch("/api/flops-waits/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let payload: unknown = null;
  try {
    payload = await res.json();
  } catch {
    /* ignore parse failure */
  }
  if (!res.ok) {
    throw new ApiError(res.status, payload ?? res.statusText);
  }
  const wait = (payload as { wait?: BackendWaitSummary } | null)?.wait;
  if (!wait) {
    throw new ApiError(502, "invalid backend wait response");
  }
  return { status: res.status, wait };
}

async function defaultListBackendWaits(
  jobId: string,
): Promise<BackendWaitSummary[]> {
  const res = await fetch(
    `/api/flops-waits?job_id=${encodeURIComponent(jobId)}&active_only=1`,
    { cache: "no-store" },
  );
  if (!res.ok) return [];
  const data = (await res.json()) as { waits?: BackendWaitSummary[] };
  return Array.isArray(data.waits) ? data.waits : [];
}

export class WatchResultManager {
  private snapshots = new Map<string, WatchEntrySnapshot>();
  private inFlightSync = new Set<string>();
  private listeners = new Set<() => void>();
  private getBridge: () => FlopsWaitBridge | null;
  private getLocation: () => Pick<
    Location,
    "origin" | "protocol" | "hostname"
  > | null;
  private registerBackendWait: (
    body: RegisterBackendWaitRequest,
  ) => Promise<RegisterBackendWaitResponse>;
  private listBackendWaits: (jobId: string) => Promise<BackendWaitSummary[]>;
  private notify: (notice: ToastNotice) => void;
  private generateId: () => string;

  constructor(deps: WatchResultManagerDeps = {}) {
    this.getBridge = deps.getBridge ?? defaultGetBridge;
    this.getLocation = deps.getLocation ?? defaultGetLocation;
    this.registerBackendWait =
      deps.registerBackendWait ?? defaultRegisterBackendWait;
    this.listBackendWaits = deps.listBackendWaits ?? defaultListBackendWaits;
    this.notify = deps.notify ?? showToast;
    this.generateId = deps.generateId ?? newId;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot(jobId: string | undefined | null): WatchEntrySnapshot {
    if (!isRealJobId(jobId)) return IDLE_SNAPSHOT;
    return this.snapshots.get(jobId) ?? IDLE_SNAPSHOT;
  }

  private setSnapshot(jobId: string, snap: WatchEntrySnapshot | null): void {
    if (!snap || snap.status === "idle") {
      this.snapshots.delete(jobId);
    } else {
      this.snapshots.set(jobId, Object.freeze(snap));
    }
    this.listeners.forEach((fn) => fn());
  }

  /** Hydrate active backend wait state so refreshed/second tabs immediately
   * reflect an ongoing backend wait and block duplicate authorization. */
  async syncJob(jobId: string | undefined | null): Promise<void> {
    if (!isRealJobId(jobId)) return;
    const current = this.snapshots.get(jobId);
    if (
      current &&
      (current.status === "requesting" || current.status === "registering")
    ) {
      return;
    }
    if (this.inFlightSync.has(jobId)) return;
    this.inFlightSync.add(jobId);
    try {
      const waits = await this.listBackendWaits(jobId);
      const latest = this.snapshots.get(jobId);
      if (
        latest &&
        (latest.status === "requesting" || latest.status === "registering")
      ) {
        return;
      }
      const active = waits.find((w) => ACTIVE_BACKEND_STATES.has(w.state));
      if (active) {
        this.setSnapshot(jobId, {
          status: "watching",
          backendState: active.state,
          waitId: active.wait_id ?? undefined,
          leaseExpiresAt: active.lease_expires_at ?? undefined,
        });
      } else if (latest?.status === "watching") {
        this.setSnapshot(jobId, null);
      }
    } catch {
      /* ignore silent hydration errors */
    } finally {
      this.inFlightSync.delete(jobId);
    }
  }

  async startWatch(target: WatchTarget): Promise<boolean> {
    if (!isRealJobId(target.jobId) || !isWatchableJobState(target.state)) {
      return false;
    }
    const existing = this.snapshots.get(target.jobId);
    if (existing && existing.status !== "idle") {
      // Duplicate click / already requesting, registering, or watching.
      return false;
    }
    const bridge = this.getBridge();
    if (!bridge) {
      return false;
    }
    const loc = this.getLocation();
    if (!loc || !loc.origin || loc.origin === "null") {
      this.notify({
        tone: "error",
        message: "无法识别当前页面来源，未登记等待",
      });
      return false;
    }

    const allowNotification = bridge.waitNotificationVersion === 1;
    this.setSnapshot(target.jobId, { status: "requesting" });

    const requestId = sanitizeIdentifier(
      `hlw_${sanitizeIdentifier(target.jobId, 24)}_${this.generateId()}`,
      64,
    );
    const req = buildRegistrationPayload(target, {
      requestId,
      allowNotification,
      location: loc,
    });

    let receipt;
    try {
      receipt = await bridge.waitForTask(req);
    } catch {
      this.setSnapshot(target.jobId, null);
      this.notify({
        tone: "error",
        message: "调用 Flops 等待接口失败，未登记",
      });
      return false;
    }

    if (!receipt || !receipt.success) {
      const reason = receipt && !receipt.success ? receipt.reason : "unavailable";
      const retryAfterMs =
        receipt && !receipt.success ? receipt.retryAfterMs : undefined;
      this.setSnapshot(target.jobId, null);
      this.notify({
        tone: reason === "declined" ? "success" : "error",
        message: humanizeWaitFailureReason(reason, retryAfterMs),
      });
      return false;
    }

    if (
      !("claimCode" in receipt) ||
      !receipt.claimCode ||
      !("endpoint" in receipt) ||
      !receipt.endpoint
    ) {
      this.setSnapshot(target.jobId, null);
      this.notify({
        tone: "error",
        message: "Flops 未返回后端认领凭据，无法启用后台等待",
      });
      return false;
    }

    this.setSnapshot(target.jobId, {
      status: "registering",
      waitId: receipt.waitId,
    });

    try {
      const { status, wait } = await this.registerBackendWait({
        job_id: target.jobId,
        endpoint: receipt.endpoint,
        claim_code: receipt.claimCode,
        claim_expires_at: receipt.claimExpiresAt ?? null,
        wait_id: receipt.waitId ?? null,
        notification_seal_pubkey: receipt.notificationSealPubkey ?? null,
        allow_notification: allowNotification,
        site_origin: loc.origin,
        graph_node_id: target.graphNodeId,
        display_name: target.displayName,
        workflow_id: target.workflowId,
        workflow_name: target.workflowName,
      });

      this.setSnapshot(target.jobId, {
        status: "watching",
        backendState: wait.state,
        waitId: wait.wait_id ?? receipt.waitId,
        leaseExpiresAt: wait.lease_expires_at ?? undefined,
      });

      if (status === 202 || wait.state === "claiming") {
        this.notify({
          tone: "success",
          message: `已交由 HoloLab 后端重试登记 ${target.displayName}（登记成功后将持续续租并回报）`,
        });
      } else {
        this.notify({
          tone: "success",
          message: `已交由 HoloLab 后端持续等待 ${target.displayName} 的结果（关闭页面后仍会续租并回报）`,
        });
      }
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const detail = err.detail as
          | { detail?: { wait?: BackendWaitSummary }; wait?: BackendWaitSummary }
          | undefined;
        const existingWait = detail?.detail?.wait ?? detail?.wait;
        this.setSnapshot(target.jobId, {
          status: "watching",
          backendState: existingWait?.state ?? "active",
          waitId: existingWait?.wait_id ?? undefined,
          leaseExpiresAt: existingWait?.lease_expires_at ?? undefined,
        });
        this.notify({
          tone: "success",
          message: `${target.displayName} 已有 HoloLab 后端在持续等待结果，无需重复登记`,
        });
        return false;
      }

      this.setSnapshot(target.jobId, null);
      const detailMsg = err instanceof Error ? err.message : "后端登记失败";
      this.notify({
        tone: "error",
        message: `HoloLab 后端未能激活等待：${detailMsg}`,
      });
      return false;
    }
  }

  /** Clears local UI snapshots only; never interrupts backend waits. */
  clearLocalState(): void {
    this.snapshots.clear();
    this.inFlightSync.clear();
    this.listeners.forEach((fn) => fn());
  }
}

export const watchResultManager = new WatchResultManager();
