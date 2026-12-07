import { fileURLToPath } from "node:url";
import { defineConfig, searchForWorkspaceRoot } from "vite";
import react from "@vitejs/plugin-react";

// In dev, the gateway lives on :8828 and this dev server on :5173. We proxy
// /api, /ws, and /proxy so the frontend can pretend it is same-origin.
export default defineConfig({
  plugins: [react()],
  define: {
    __EMBED_BUILD_ID__: JSON.stringify(`hl-${Date.now().toString(36)}`),
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  server: {
    port: 5173,
    fs: {
      allow: [
        searchForWorkspaceRoot(process.cwd()),
        fileURLToPath(new URL("../../website/content/zh/use/agent-oriented.md", import.meta.url)),
        fileURLToPath(new URL("../../website/src/i18n/zh.json", import.meta.url)),
      ],
    },
    proxy: {
      "/api": "http://127.0.0.1:8828",
      "/openapi.json": "http://127.0.0.1:8828",
      "/proxy": "http://127.0.0.1:8828",
      "/ws": {
        target: "ws://127.0.0.1:8828",
        ws: true,
      },
    },
  },
});
