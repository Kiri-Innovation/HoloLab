import React from "react";
import { createRoot } from "react-dom/client";
import { ReactFlowProvider } from "@xyflow/react";
import { NodeViewerFrame } from "../../src/canvas/NodeViewerFrame";
import { LagsplatPreview } from "../../src/canvas/LagsplatPreview";
import { Colmap4DPreview } from "../../src/canvas/Colmap4DPreview";
import { ViewerBusScope } from "../../src/canvas/ViewerBus";

function Gaussian({ embed, title }: { embed: string; title: string }) {
  const asset = embed === "ftgsply" ? "tiny.ftgs.ply" : "tiny.splatv";
  return <NodeViewerFrame viewer={{ id: embed + "_scene", title, renderer: "iframe", entry: "", live_globs: [] }}
    sceneUrl={`/colmaputil/index.html?embed=${embed}&hud=1&src=/timeline-fixture/${asset}`}
    packName="fixture" packVersion="0.0.1" assignedNodeId={null} frames={[]} running={false}
    workflowViewLoaded={false} workflowViewManaged={false} />;
}

function SplaTV() {
  if (!new URLSearchParams(location.search).has("stg")) return <Gaussian embed="splatv" title="SplaTV" />;
  return <NodeViewerFrame
    viewer={{ id: "splatv_scene", title: "SplaTV", renderer: "iframe", entry: "" }}
    assetUrl="/timeline-fixture/stg/index.html" packName="stg-to-splatv" packVersion="0.1.2"
    assignedNodeId={null} frames={[]} running={false} workflowViewLoaded={false} workflowViewManaged={false}
    historyTarget={{ handle_id: "splatv", proxy_url: "/timeline-fixture/tiny.splatv", node_id: "fixture" }} />;
}

function Colmap({ name }: { name: string }) {
  return <section aria-label={name}>
    <Colmap4DPreview baseUrl={`/proxy/test/${name}`} imagesUrl="" camsOnly />
  </section>;
}

createRoot(document.getElementById("root")!).render(<ReactFlowProvider>
  <main style={{ display: "grid", gridTemplateColumns: "repeat(3, 350px)", gap: 12 }}>
    <ViewerBusScope>
      <Gaussian embed="ftgsply" title="FTGS" />
      {new URLSearchParams(location.search).has("pi4") && <NodeViewerFrame
        viewer={{ id: "type-viewer", title: "Pi4", renderer: "iframe", entry: "" }}
        assetUrl="/timeline-fixture/pi4/index.html" packName="fixture" packVersion="0.0.1"
        assignedNodeId={null} frames={[{ proxy_url: "/proxy/test/pi4", iteration: null, node_id: null }]}
        running={false} workflowViewLoaded={false} workflowViewManaged={false} />}
      <SplaTV />
      <Colmap name="short" />
      <Colmap name="long" />
      <LagsplatPreview baseUrl="/timeline-fixture/lag" />
      <NodeViewerFrame viewer={{ id: "legacy", title: "Legacy", renderer: "iframe", entry: "", live_globs: [] }}
        assetUrl="/timeline-fixture/legacy.html" packName="fixture" packVersion="0.0.1"
        assignedNodeId={null} frames={[]} running={false} workflowViewLoaded={false} workflowViewManaged={false} />
    </ViewerBusScope>
    <ViewerBusScope><Colmap name="isolated" /></ViewerBusScope>
  </main>
</ReactFlowProvider>);
