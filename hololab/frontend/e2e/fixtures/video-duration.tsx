import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { ReactFlow, ReactFlowProvider } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import "../../src/styles.css";
import { AlgorithmNode } from "../../src/canvas/AlgorithmNode";
import { Preview } from "../../src/canvas/previews";

type HandleFixture = {
  handleId: string;
  proxyUrl: string;
  label: string;
};

const HANDLES: Record<string, HandleFixture> = {
  vfr167: {
    handleId: "handle-vfr-1665620",
    proxyUrl: "/proxy/fixture/vfr167",
    label: "1.665620s VFR",
  },
  clip342: {
    handleId: "handle-clip-342",
    proxyUrl: "/proxy/fixture/clip342",
    label: "3.42s clip",
  },
  unknown: {
    handleId: "handle-unknown",
    proxyUrl: "/proxy/fixture/unknown",
    label: "unknown duration",
  },
};

const previewSpec = { viewer: "video-grid" as const, member: null };
const pack = {
  name: "k4d/images-4d-to-video",
  version: "0.2.0",
  node_ids: [],
  manifest_hash: "fixture-vfr",
  inputs: {},
  outputs: { video: { tags: ["video-source"], storage: "dir", preview: previewSpec } },
  params: {},
};

function Harness() {
  const [selected, setSelected] = useState<keyof typeof HANDLES>("vfr167");
  const current = HANDLES[selected];
  const nodeData = {
    pack,
    assigned_node_id: null,
    previewOpen: "video",
    previews: {
      video: {
        port_name: "video",
        handle_id: current.handleId,
        node_id: "fixture",
        proxy_url: current.proxyUrl,
        storage: "dir",
        absolute_path: "",
        deleted: false,
        tags: ["video-source"],
        preview: previewSpec,
      },
    },
  };

  return (
    <div style={{ display: "grid", gridTemplateColumns: "460px 360px", gap: 16, height: "100vh", padding: 12, boxSizing: "border-box" }}>
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div style={{ display: "flex", gap: 6 }}>
          {(Object.keys(HANDLES) as Array<keyof typeof HANDLES>).map((key) => (
            <button key={key} type="button" data-switch={key} onClick={() => setSelected(key)}>
              {HANDLES[key].label}
            </button>
          ))}
        </div>
        <div style={{ flex: 1, minHeight: 360 }} data-testid="canvas-host">
          <ReactFlowProvider>
            <ReactFlow
              nodes={[{ id: "nmimg4dvid", type: "algorithm", position: { x: 16, y: 16 }, data: nodeData }]}
              nodeTypes={{ algorithm: AlgorithmNode }}
              defaultViewport={{ x: 0, y: 0, zoom: 1 }}
            />
          </ReactFlowProvider>
        </div>
      </div>
      <div data-testid="single-video-host">
        <Preview
          spec={{ viewer: "video", member: "output.mp4" }}
          baseUrl={current.proxyUrl}
          storage="dir"
          tags={["video-source"]}
          handleId={current.handleId}
        />
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Harness />);
