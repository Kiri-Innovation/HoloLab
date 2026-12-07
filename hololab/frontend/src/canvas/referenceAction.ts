import { flopsInsertReference, flopsInsertReferenceAvailable, type FlopsInsertReferenceParams } from "../flops";
import { referenceSnapshotDocument, resolveReference } from "./referenceSnapshot";

export type RefKind =
  | "library-resource"
  | "library-folder"
  | "workflow"
  | "run"
  | "job"
  | "handle"
  | "pack"
  | "node"
  | "graph-node"
  // Index / collection kinds — they name a *page*, not a resource, so
  // they carry NO id. See ``hololab.gateway.refs._INDEX_KINDS``.
  | "workflows"
  | "artifacts";

export interface ReferenceInput {
  kind: RefKind;
  id: string;
  comment?: string;
  referenceDisplay?: { title: string; subtitle: string };
}

export interface ReferenceOutcome {
  state: "inserted" | "copied" | "err";
  message: string;
  retryText?: string;
  insertionError?: string;
}

export function formatToken(kind: RefKind, id: string, comment?: string): string {
  // Index kinds render without the ``/id`` segment — the token is
  // ``hololab://workflows`` on its own. Every other kind carries the id.
  const base = id ? `hololab://${kind}/${id}` : `hololab://${kind}`;
  return comment ? `${base}  # ${comment}` : base;
}

function truncateSnapshot(text: string): string {
  const limit = 60 * 1024;
  const bytes = new TextEncoder().encode(text);
  if (bytes.length <= limit) return text;
  return `${new TextDecoder().decode(bytes.slice(0, limit - 32))}\n\n_摘要已截断。_`;
}

export async function writeToClipboard(text: string): Promise<boolean> {
  // navigator.clipboard requires a secure context; fall back to the
  // document.execCommand path so the button still works over plain http
  // (which is exactly how the LAN case runs).
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* fall through to the legacy path */
    }
  }
  let ta: HTMLTextAreaElement | undefined;
  try {
    ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    ta?.remove();
  }
}

async function resolvedSnapshot(kind: RefKind, token: string) {
  // The resolver DTO is the one snapshot source for every UI anchor.
  // If the gateway is temporarily unavailable, retain a useful, clearly
  // limited reference rather than silently claiming a full resource view.
  let snapshotText: string;
  try {
    snapshotText = referenceSnapshotDocument(await resolveReference(token));
  } catch {
    snapshotText = referenceSnapshotDocument({
      kind,
      ref: token,
      resource: { resolver_status: "unavailable" },
      related: {},
    });
  }
  return { text: truncateSnapshot(snapshotText), mediaType: "text/markdown" } as const;
}

async function insertOne({ kind, id, comment, referenceDisplay }: ReferenceInput) {
  const origin = window.location.origin;
  const path = kind === "run" ? `api/snapshots/${id}` : kind === "library-resource" ? `api/library/resources/${id}` : kind === "library-folder" ? `library?folder=${id}` : kind === "workflow" ? `w/${id}` : id ? `${kind}/${id}` : kind;
  let uri = new URL(`/${path}`, origin).toString();
  let snapshot: FlopsInsertReferenceParams["snapshot"];
  if (kind === "graph-node" || kind === "workflow") {
    const token = formatToken(kind, id);
    const resolveUrl = new URL("/api/resolve", origin);
    resolveUrl.searchParams.set("ref", token);
    if (kind === "graph-node") uri = resolveUrl.toString();
    snapshot = {
      text: `HoloLab locator: ${token}\nFor current data, GET on demand: ${resolveUrl}`,
      mediaType: "text/plain",
    };
  } else {
    snapshot = await resolvedSnapshot(kind, formatToken(kind, id, comment));
  }
  const payload: FlopsInsertReferenceParams = {
    schemaVersion: 1,
    provider: "hololab",
    type: kind === "graph-node" ? "workflow_node" : kind.replace(/-/g, "_"),
    // This is the actual running instance, never the old marketing host.
    resource: { uri },
    display: {
      title: referenceDisplay?.title ?? `HoloLab ${kind}`,
      subtitle: referenceDisplay?.subtitle ?? comment ?? formatToken(kind, id),
      icon: kind === "graph-node" || kind === "workflow" ? "workflow" : "external",
    },
    access: { mode: "link_only" },
    snapshot,
  };
  return flopsInsertReference(payload);
}

export async function copyReferenceText(text: string, insertionError?: string): Promise<ReferenceOutcome> {
  const ok = await writeToClipboard(text);
  const copyMessage = ok
    ? insertionError ? "已复制，可粘贴到对话" : "已复制引用"
    : "复制失败：浏览器未能写入剪贴板，请重试复制";
  const message = insertionError ? `${insertionError}。${copyMessage}` : copyMessage;
  return ok
    ? { state: "copied", message, insertionError }
    : { state: "err", message, retryText: text, insertionError };
}

export async function sendReferences(references: ReferenceInput[]): Promise<ReferenceOutcome> {
  if (references.length === 0) return { state: "err", message: "请先选择引用" };
  if (!flopsInsertReferenceAvailable()) {
    return copyReferenceText(references.map(r => formatToken(r.kind, r.id, r.comment)).join("\n"));
  }
  // The declared v1 API accepts one reference, with no batch/relationship field.
  // Preserve each resource's identity; don't invent a synthetic collection.
  for (let i = 0; i < references.length; i++) {
    let reason: string;
    try {
      const result = await insertOne(references[i]);
      if (result.success) continue;
      reason = result.reason || "接口未提供原因";
    } catch (error) {
      reason = error instanceof Error ? error.message : String(error);
    }
    // A failed insertion must still give the user usable reference text.
    // Stop at the first failure and copy only the unconfirmed remainder so
    // confirmed insertions aren't duplicated. A thrown response can be
    // ambiguous: never retry insertion automatically.
    const remaining = references.slice(i).map(r => formatToken(r.kind, r.id, r.comment)).join("\n");
    return copyReferenceText(remaining,
      `已插入 ${i}/${references.length} 条；第 ${i + 1} 条插入失败：${reason}（剩余 ${references.length - i} 条未插入）`);
  }
  return { state: "inserted", message: `已插入 Flops 输入框（${references.length} 条）` };
}

// Shared with the process lens: one bridge attempt, then clipboard + feedback.
export async function insertOrCopyReference(payload: FlopsInsertReferenceParams, text: string): Promise<ReferenceOutcome> {
  if (!flopsInsertReferenceAvailable()) return copyReferenceText(text);
  try {
    const result = await flopsInsertReference(payload);
    if (result.success) return { state: "inserted", message: "已插入 Flops 输入框" };
    return copyReferenceText(text, `插入失败：${result.reason || "接口未提供原因"}`);
  } catch {
    return copyReferenceText(text, "插入未确认，不自动重试");
  }
}
