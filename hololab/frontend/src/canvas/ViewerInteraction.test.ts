import { describe, expect, it } from "vitest";
import {
  VIEWER_INTERACTION_BORDER_PX,
  viewerInteractionBorder,
  viewerInteractionStyle,
} from "./ViewerInteraction";
import { clampViewerFrameHeight } from "./NodeViewerFrame";

describe("ViewerInteraction layout-invariant focus border", () => {
  it("keeps border width strictly constant between inactive and active states", () => {
    expect(VIEWER_INTERACTION_BORDER_PX).toBe(1);
    expect(viewerInteractionBorder(false)).toBe("1px solid var(--border-strong)");
    expect(viewerInteractionBorder(true)).toBe("1px solid var(--accent)");
  });

  it("uses non-layout-affecting outline for active emphasis", () => {
    const inactive = viewerInteractionStyle(false);
    const active = viewerInteractionStyle(true);
    expect(inactive.border).toBe("1px solid var(--border-strong)");
    expect(inactive.outline).toBe("none");
    expect(active.border).toBe("1px solid var(--accent)");
    expect(active.outline).toBe("1px solid var(--accent)");
    expect(active.outlineOffset).toBe("-1px");
  });
});

describe("clampViewerFrameHeight border-box compensation", () => {
  it("adds top+bottom border height so exact-fit viewers do not overflow by 2px", () => {
    expect(clampViewerFrameHeight(300)).toBe(302);
    expect(clampViewerFrameHeight(326)).toBe(328);
    expect(clampViewerFrameHeight(505.2)).toBe(508);
    expect(clampViewerFrameHeight(518)).toBe(520);
  });

  it("still clamps within [MIN_VIEWER_HEIGHT=160, MAX_VIEWER_HEIGHT=520]", () => {
    expect(clampViewerFrameHeight(40)).toBe(160);
    expect(clampViewerFrameHeight(519)).toBe(520);
    expect(clampViewerFrameHeight(1200)).toBe(520);
  });
});
