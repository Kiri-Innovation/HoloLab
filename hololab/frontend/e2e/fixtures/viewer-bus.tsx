import React, { useRef } from "react";
import { createRoot } from "react-dom/client";
import { ViewerBusScope, useViewerBusFrame } from "../../src/canvas/ViewerBus";

function Viewer({ name, url }: { name: string; url?: string }) {
  const ref = useRef<HTMLIFrameElement>(null);
  const connect = useViewerBusFrame(ref);
  return <iframe ref={ref} title={name} src={url ?? `/bus-fixture/${name}`} onLoad={connect}
    sandbox="allow-scripts allow-same-origin" width={220} height={125} />;
}

const foreign = new URL("/bus-fixture/foreign", location.href);
foreign.hostname = location.hostname === "localhost" ? "127.0.0.1" : "localhost";

createRoot(document.getElementById("root")!).render(<>
  <ViewerBusScope>
    <Viewer name="chart" />
    <Viewer name="note" />
    <Viewer name="wrapper" />
    <Viewer name="foreign" url={foreign.href} />
  </ViewerBusScope>
  <ViewerBusScope><Viewer name="other canvas" url="/bus-fixture/isolated" /></ViewerBusScope>
  <iframe title="unregistered" src="/bus-fixture/unregistered" />
</>);
