import { describe, expect, it } from "vitest";
import { canvasDocumentTitle, DEFAULT_DOCUMENT_TITLE } from "./documentTitle";

describe("canvasDocumentTitle", () => {
  it("uses the current canvas title once loaded", () => {
    expect(canvasDocumentTitle("STG 训练流程", true)).toBe("STG 训练流程");
    expect(canvasDocumentTitle("  rig-calib v2  ", true)).toBe("rig-calib v2");
  });

  it("falls back to default title while loading or when blank", () => {
    expect(canvasDocumentTitle("untitled", false)).toBe(DEFAULT_DOCUMENT_TITLE);
    expect(canvasDocumentTitle("", true)).toBe(DEFAULT_DOCUMENT_TITLE);
    expect(canvasDocumentTitle("   ", true)).toBe(DEFAULT_DOCUMENT_TITLE);
    expect(canvasDocumentTitle(null, true)).toBe(DEFAULT_DOCUMENT_TITLE);
    expect(canvasDocumentTitle(undefined, true)).toBe(DEFAULT_DOCUMENT_TITLE);
  });
});
