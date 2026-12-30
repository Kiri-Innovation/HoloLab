import { ApiError } from "../api";
import { NetworkError } from "../net";

export type CaseErrorKind = "transport" | "server" | "client" | "local";
export type CaseErrorSource = "action" | "sync";
export type CaseSyncChannel = "cases" | "snapshot";
export type CaseActionContext =
  | "load"
  | "snapshot"
  | "save"
  | "create"
  | "rename"
  | "delete"
  | "reorder"
  | "reload"
  | "run"
  | "star"
  | "action";

export interface CaseErrorNotice {
  message: string;
  source: CaseErrorSource;
  kind: CaseErrorKind;
  channel?: CaseSyncChannel;
  status: number | null;
  dismissible: boolean;
  retryable: boolean;
}

const ACTION_LABELS: Record<CaseActionContext, string> = {
  load: "同步 Case 状态",
  snapshot: "加载 Case 快照",
  save: "保存 Case 值",
  create: "创建 Case",
  rename: "重命名 Case",
  delete: "删除 Case",
  reorder: "调整 Case 顺序",
  reload: "重新载入 Case 值",
  run: "运行 Case",
  star: "更新版本星标",
  action: "Case 操作",
};

const PROXY_DISCONNECT_STATUSES = new Set([502, 503, 504]);

export function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

export function isTransportCaseError(err: unknown): boolean {
  if (err instanceof NetworkError) {
    return err.status === null;
  }
  if (err instanceof TypeError) {
    return true;
  }
  if (err instanceof DOMException && err.name === "NetworkError") {
    return true;
  }
  if (err instanceof Error) {
    return /failed to fetch|networkerror|load failed|fetch failed|network unreachable|ECONN/i.test(
      err.message,
    );
  }
  if (typeof err === "string") {
    return /TypeError:\s*Failed to fetch|Failed to fetch|NetworkError|Load failed|fetch failed/i.test(
      err,
    );
  }
  return false;
}

function extractApiDetail(detail: unknown, status: number): string {
  if (typeof detail === "string") {
    const trimmed = detail.trim();
    return trimmed && trimmed !== `HTTP ${status}` ? trimmed : "";
  }
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object" && "msg" in item) {
          const msg = String((item as { msg?: unknown }).msg ?? "").trim();
          const loc = Array.isArray((item as { loc?: unknown }).loc)
            ? (item as { loc: unknown[] }).loc.filter((part) => part !== "body").join(".")
            : "";
          return loc && msg ? `${loc}: ${msg}` : msg;
        }
        return "";
      })
      .filter(Boolean);
    return parts.join("；");
  }
  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    if ("detail" in record) {
      return extractApiDetail(record.detail, status);
    }
    if (typeof record.message === "string") {
      return record.message.trim();
    }
  }
  return "";
}

export function classifyCaseError(err: unknown): {
  kind: CaseErrorKind;
  status: number | null;
  detail: string;
} {
  if (err instanceof ApiError) {
    const detail = extractApiDetail(err.detail, err.status) || (err.message !== `HTTP ${err.status}` ? err.message.trim() : "");
    const isServer = err.status >= 500 || err.status === 408 || err.status === 429;
    return {
      kind: isServer ? "server" : "client",
      status: err.status,
      detail,
    };
  }
  if (err instanceof NetworkError) {
    if (err.status !== null) {
      return {
        kind: "server",
        status: err.status,
        detail: "",
      };
    }
    return { kind: "transport", status: null, detail: "" };
  }
  if (isTransportCaseError(err)) {
    return { kind: "transport", status: null, detail: "" };
  }
  if (err instanceof Error) {
    return { kind: "local", status: null, detail: err.message.trim() };
  }
  if (typeof err === "string") {
    return { kind: "local", status: null, detail: err.replace(/^(?:Error|TypeError|ApiError):\s*/i, "").trim() };
  }
  return { kind: "local", status: null, detail: String(err) };
}

export function shouldSuppressBackgroundSyncError(err: unknown, connected: boolean): boolean {
  if (isAbortError(err)) return true;
  if (connected) return false;
  const { kind, status } = classifyCaseError(err);
  if (kind === "transport") return true;
  if (kind === "server" && status !== null && PROXY_DISCONNECT_STATUSES.has(status)) {
    return true;
  }
  return false;
}

function failTitle(label: string): string {
  return /[A-Za-z0-9]$/.test(label) ? `${label} 失败` : `${label}失败`;
}

export function formatCaseError(
  err: unknown,
  context: CaseActionContext = "action",
  opts?: { connected?: boolean },
): string {
  const title = failTitle(ACTION_LABELS[context]);
  const connected = opts?.connected ?? true;
  const { kind, status, detail } = classifyCaseError(err);
  const detailSuffix = detail ? `：${detail}` : "";

  if (kind === "transport") {
    if (context === "load" || context === "snapshot") {
      return connected
        ? `${title}：实时通道已连接，但 HTTP 接口无响应，请检查网关或代理后重试。`
        : `${title}：当前与网关断开连接，请等待连接恢复后重试。`;
    }
    return connected
      ? `${title}：无法访问网关 HTTP 接口（网络中断或代理异常），请检查网络后重试。`
      : `${title}：当前与网关断开连接，请等待顶部状态恢复为 connected 后重试。`;
  }

  if (kind === "server") {
    if (status === 408) {
      return `${title}：请求超时（HTTP 408）${detailSuffix}，请稍后重试。`;
    }
    if (status === 429) {
      return `${title}：请求过于频繁（HTTP 429）${detailSuffix}，请稍后重试。`;
    }
    if (status !== null) {
      return `${title}：服务端异常（HTTP ${status}）${detailSuffix}，请稍后重试。`;
    }
    return `${title}：服务端暂时不可用，请稍后重试。`;
  }

  if (kind === "client" && status !== null) {
    if (status === 401 || status === 403) {
      return `${title}：权限或认证不足（HTTP ${status}）${detailSuffix}。`;
    }
    if (status === 404) {
      return `${title}：目标工作流、Case 或快照不存在（HTTP 404）${detailSuffix}，请刷新页面。`;
    }
    if (status === 409) {
      return `${title}：存在版本或状态冲突（HTTP 409）${detailSuffix}，请刷新最新状态后重试。`;
    }
    return `${title}（HTTP ${status}）${detailSuffix}。`;
  }

  if (detail) {
    return detail;
  }
  return `${title}，请稍后重试。`;
}

export function makeCaseSyncNotice(
  err: unknown,
  channel: CaseSyncChannel,
  connected: boolean,
): CaseErrorNotice | null {
  if (shouldSuppressBackgroundSyncError(err, connected)) return null;
  const { kind, status } = classifyCaseError(err);
  const context: CaseActionContext = channel === "snapshot" ? "snapshot" : "load";
  return {
    message: formatCaseError(err, context, { connected }),
    source: "sync",
    kind,
    channel,
    status,
    dismissible: true,
    retryable: kind === "transport" || kind === "server",
  };
}

export function makeCaseActionNotice(
  err: unknown,
  context: CaseActionContext,
  connected: boolean,
): CaseErrorNotice {
  const { kind, status } = classifyCaseError(err);
  return {
    message: formatCaseError(err, context, { connected }),
    source: "action",
    kind,
    status,
    dismissible: true,
    retryable: false,
  };
}

export function isSyncNoticeSuppressedWhileOffline(
  notice: CaseErrorNotice | null,
  connected: boolean,
): boolean {
  if (!notice || notice.source !== "sync" || connected) return false;
  if (notice.kind === "transport") return true;
  return (
    notice.kind === "server" &&
    notice.status !== null &&
    PROXY_DISCONNECT_STATUSES.has(notice.status)
  );
}

export function selectVisibleCaseNotice(
  actionError: CaseErrorNotice | null,
  syncError: CaseErrorNotice | null,
  connected: boolean,
): CaseErrorNotice | null {
  if (actionError) return actionError;
  if (!syncError) return null;
  if (isSyncNoticeSuppressedWhileOffline(syncError, connected)) return null;
  return syncError;
}

export function isCaseHttpDegraded(
  syncError: CaseErrorNotice | null,
  connected: boolean,
): boolean {
  if (!connected || !syncError || syncError.source !== "sync") return false;
  return syncError.kind === "transport" || syncError.kind === "server";
}
