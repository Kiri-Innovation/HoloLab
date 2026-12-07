import { useState } from "react";
import agentGuide from "../../../website/content/zh/use/agent-oriented.md?raw";
import labels from "../../../website/src/i18n/zh.json";
import { writeToClipboard } from "./canvas/referenceAction";
import { CONTROL_STYLE } from "./ui/controlStyles";
import { Modal } from "./ui/Modal";

const [, promptTemplate = ""] = agentGuide.match(/<div class="copyable-code">\s*```text\r?\n([^]*?)```/) ?? [];
if (!promptTemplate.includes("<URL>")) {
  throw new Error("The official HoloLab Skill prompt must contain <URL>.");
}

export function GallerySkill() {
  const [open, setOpen] = useState(false);

  return (
    <>
      <button type="button" aria-haspopup="dialog" style={{ ...CONTROL_STYLE, gap: 6 }} onClick={() => setOpen(true)}>
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2"
          strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
          <path d="M10 6H3v7h4c0 2-1 3-3 4v2c4-1 6-4 6-8V6Z" />
          <path d="M21 6h-7v7h4c0 2-1 3-3 4v2c4-1 6-4 6-8V6Z" />
        </svg>
        SKILL
      </button>
      {open && <SkillPrompt prompt={promptTemplate.replace("<URL>", window.location.origin)} onClose={() => setOpen(false)} />}
    </>
  );
}

function SkillPrompt({ prompt, onClose }: { prompt: string; onClose: () => void }) {
  const [feedback, setFeedback] = useState("");

  return (
    <Modal open onClose={onClose} title="SKILL">
      <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: "var(--space-2)" }}>
        <span role="status" style={{ fontSize: "var(--fs-sm)", color: "var(--text-muted)" }}>{feedback}</span>
        <button type="button" style={CONTROL_STYLE} onClick={async (event) => {
          const button = event.currentTarget;
          const copied = await writeToClipboard(prompt);
          if (document.activeElement === document.body) button.focus({ preventScroll: true });
          setFeedback(copied ? labels.copiedCode : labels.copyCodeFailed);
        }}>
          {labels.copyCode}
        </button>
      </div>
      <pre style={{
        margin: "var(--space-2) 0 0",
        padding: "var(--space-3)",
        border: "1px solid var(--border)",
        borderRadius: "var(--radius-sm)",
        background: "var(--surface-2)",
        fontSize: "var(--fs-sm)",
        whiteSpace: "pre-wrap",
        overflowWrap: "anywhere",
      }}>{prompt}</pre>
    </Modal>
  );
}
