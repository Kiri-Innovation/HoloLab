import { createContext, useContext } from "react";

export const PreviewFullscreenContext = createContext(false);

export function usePreviewIsFullscreen() {
  return useContext(PreviewFullscreenContext);
}

export const PreviewParallelContext = createContext(false);

export function usePreviewIsParallel() {
  return useContext(PreviewParallelContext);
}
