export const DEFAULT_DOCUMENT_TITLE = "HoloLab";

/**
 * Browser tab title for the workflow canvas.
 * Matches the current canvas title once loaded, and falls back to the
 * default application title while loading or when blank.
 */
export function canvasDocumentTitle(
  workflowName: string | null | undefined,
  loaded = true,
): string {
  if (!loaded) return DEFAULT_DOCUMENT_TITLE;
  const trimmed = typeof workflowName === "string" ? workflowName.trim() : "";
  return trimmed || DEFAULT_DOCUMENT_TITLE;
}
