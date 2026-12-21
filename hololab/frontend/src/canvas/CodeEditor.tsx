import { useMemo, useRef, type KeyboardEvent } from "react";
import { tokenizePython } from "./pythonHighlight";
import "./code-editor.css";

export interface CodeEditorProps {
  name: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  readOnly?: boolean;
  disabled?: boolean;
  rows?: number;
  compact?: boolean;
  ariaInvalid?: boolean;
}

/**
 * Monospace multiline Python syntax-highlighted string editor.
 * Storage, binding, and transport remain the exact raw string.
 */
export function CodeEditor({
  name,
  value,
  onChange,
  placeholder = "Python 表达式或代码",
  readOnly = false,
  disabled = false,
  rows = 2,
  compact = false,
  ariaInvalid = false,
}: CodeEditorProps) {
  const preRef = useRef<HTMLPreElement>(null);
  const tokens = useMemo(() => tokenizePython(value), [value]);

  const syncScroll = (target: HTMLTextAreaElement) => {
    if (!preRef.current) return;
    preRef.current.scrollTop = target.scrollTop;
    preRef.current.scrollLeft = target.scrollLeft;
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (readOnly || disabled) return;
    if (event.key === "Tab") {
      event.preventDefault();
      const el = event.currentTarget;
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const indent = "  ";
      if (event.shiftKey) {
        const lineStart = value.lastIndexOf("\n", start - 1) + 1;
        if (value.slice(lineStart, lineStart + 2) === indent) {
          const next = value.slice(0, lineStart) + value.slice(lineStart + 2);
          onChange(next);
          requestAnimationFrame(() => {
            el.selectionStart = Math.max(lineStart, start - 2);
            el.selectionEnd = Math.max(lineStart, end - 2);
          });
        }
      } else {
        const next = value.slice(0, start) + indent + value.slice(end);
        onChange(next);
        requestAnimationFrame(() => {
          el.selectionStart = start + indent.length;
          el.selectionEnd = start + indent.length;
        });
      }
    }
  };

  // Trailing newline ensures the mirrored <pre> matches textarea height on blank last lines.
  const trailingBreak = value.endsWith("\n") ? "\n" : "";

  return (
    <div
      className={`hl-code-editor nodrag nopan nowheel${compact ? " hl-code-editor--compact" : ""}`}
      data-hl-code-editor=""
      data-invalid={ariaInvalid ? "true" : undefined}
    >
      <pre ref={preRef} className="hl-code-editor-highlight" aria-hidden="true">
        {value.length === 0 ? (
          <span className="hl-code-editor-placeholder">{placeholder}</span>
        ) : (
          <>
            {tokens.map((token, idx) =>
              token.kind === "plain" ? (
                token.text
              ) : (
                <span key={idx} className={`hl-py-${token.kind}`}>
                  {token.text}
                </span>
              ),
            )}
            {trailingBreak}
          </>
        )}
      </pre>
      <textarea
        className="hl-code-editor-input"
        aria-label={name}
        aria-invalid={ariaInvalid || undefined}
        value={value}
        rows={rows}
        readOnly={readOnly}
        disabled={disabled}
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        autoComplete="off"
        placeholder={placeholder}
        onKeyDown={handleKeyDown}
        onScroll={(e) => syncScroll(e.currentTarget)}
        onChange={(e) => onChange(e.target.value)}
      />
    </div>
  );
}
