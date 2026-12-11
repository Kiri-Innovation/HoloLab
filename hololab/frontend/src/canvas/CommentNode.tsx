import { useEffect, useRef, useState } from "react";
import type { NodeProps } from "@xyflow/react";
import { useCanvasContext } from "./CanvasContext";
import { normalizeNodeComment } from "./NodeCommentBanner";
import "./nodeComment.css";

export interface CommentNodeData extends Record<string, unknown> {
  kind: "comment";
  comment?: string | null;
  readOnly?: boolean;
}

/**
 * A pure, zero-port standalone comment card on the canvas.
 *
 * Follows ViewNode's minimalist surface tokens while stripping every
 * execution/port/status ornament so the text content stands on its own.
 */
export function CommentNode({ id, data, selected }: NodeProps) {
  const d = data as CommentNodeData;
  const { onCommentNodeChange } = useCanvasContext();
  const readOnly = Boolean(d.readOnly);
  const persisted = normalizeNodeComment(d.comment);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<string>(d.comment ?? "");
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    if (!editing) {
      setDraft(d.comment ?? "");
    }
  }, [d.comment, editing]);

  useEffect(() => {
    if (!selected && editing) {
      setEditing(false);
    }
  }, [selected, editing]);

  useEffect(() => {
    if (!editing) return;
    const el = textareaRef.current;
    if (!el) return;
    el.focus();
    const len = el.value.length;
    el.setSelectionRange(len, len);
    el.style.height = "auto";
    el.style.height = `${Math.max(52, el.scrollHeight)}px`;
  }, [editing]);

  const enterEdit = () => {
    if (readOnly) return;
    setDraft(d.comment ?? "");
    setEditing(true);
  };

  const commitAndExit = (raw: string) => {
    const normalized = normalizeNodeComment(raw);
    onCommentNodeChange?.(id, normalized);
    setDraft(normalized ?? "");
    setEditing(false);
  };

  return (
    <div
      className={`hololab-node hl-comment-node${editing ? " is-editing" : ""}`}
      data-hl-comment-node={id}
      onDoubleClick={(event) => {
        if (readOnly || editing) return;
        event.stopPropagation();
        enterEdit();
      }}
      style={{
        width: 260,
        minHeight: 72,
        background: "var(--surface-2)",
        border: `1px solid ${selected ? "var(--accent)" : "var(--border-strong)"}`,
        borderRadius: "var(--radius-md)",
        boxShadow: "var(--rf-node-shadow)",
        fontFamily: "var(--font-sans)",
        color: "var(--text-body)",
        position: "relative",
        transition: "border-color var(--dur-fast) var(--ease), box-shadow var(--dur-fast) var(--ease)",
        overflow: "hidden",
      }}
    >
      <div className="hl-comment-node-header">
        <span className="hl-comment-node-label">comment</span>
      </div>
      <div className="hl-comment-node-body">
        {editing && !readOnly ? (
          <textarea
            ref={textareaRef}
            className="nodrag nowheel hl-comment-node-editor"
            aria-label="编辑注释内容"
            placeholder="输入注释内容…"
            value={draft}
            onChange={(event) => {
              const next = event.target.value;
              setDraft(next);
              event.target.style.height = "auto";
              event.target.style.height = `${Math.max(52, event.target.scrollHeight)}px`;
              onCommentNodeChange?.(id, normalizeNodeComment(next));
            }}
            onBlur={(event) => commitAndExit(event.target.value)}
            onMouseDown={(event) => event.stopPropagation()}
            onKeyDown={(event) => {
              event.stopPropagation();
              if (event.nativeEvent.isComposing) return;
              if (event.key === "Escape" || ((event.metaKey || event.ctrlKey) && event.key === "Enter")) {
                event.preventDefault();
                commitAndExit(event.currentTarget.value);
              }
            }}
          />
        ) : persisted !== null ? (
          <div className="hl-comment-node-text" data-hl-comment-card-text="">
            {persisted}
          </div>
        ) : (
          <div className="hl-comment-node-placeholder">
            {readOnly ? "（空注释）" : "双击输入注释…"}
          </div>
        )}
      </div>
    </div>
  );
}
