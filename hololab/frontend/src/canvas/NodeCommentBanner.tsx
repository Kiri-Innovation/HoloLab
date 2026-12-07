import "./nodeComment.css";

/**
 * Normalize an optional node-level plain-text comment.
 * Blank / whitespace-only values mean "no comment" and must not render.
 */
export function normalizeNodeComment(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  return value.trim().length > 0 ? value : null;
}

/**
 * Rounded-rectangle plain-text comment block positioned directly above a
 * canvas node. Anchored with ``bottom: calc(100% + 8px)`` so multi-line text
 * grows upward without shifting the node card or blocking any left/right ports.
 */
export function NodeCommentBanner({ comment }: { comment?: string | null }) {
  const text = normalizeNodeComment(comment);
  if (text === null) return null;
  return (
    <div
      className="hl-node-comment"
      data-hl-node-comment=""
      role="note"
      aria-label="节点备注"
    >
      {text}
    </div>
  );
}

export function NodeCommentField({
  value,
  onChange,
}: {
  value: string;
  onChange: (next: string | null) => void;
}) {
  const hasContent = value.length > 0;
  return (
    <section className="hl-inspector-comment" aria-label="Comment">
      <div className="hl-inspector-comment-header">
        <h3 className="hl-inspector-comment-title">Comment</h3>
        {hasContent && (
          <button
            type="button"
            className="hl-node-comment-clear"
            data-hl-node-comment-clear=""
            aria-label="清空节点备注"
            onClick={() => onChange(null)}
          >
            清空
          </button>
        )}
      </div>
      <textarea
        className="hl-node-comment-input"
        data-hl-node-comment-input=""
        aria-label="节点备注"
        placeholder="添加节点备注（纯文本，显示在节点上方，不影响运行）"
        rows={3}
        value={value}
        onChange={(event) => {
          const next = event.target.value;
          onChange(next.length === 0 ? null : next);
        }}
        onBlur={(event) => {
          if (event.target.value.length > 0 && event.target.value.trim().length === 0) {
            onChange(null);
          }
        }}
      />
    </section>
  );
}
