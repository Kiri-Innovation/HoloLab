import { createRoot } from 'react-dom/client';
import { ReactFlow, ReactFlowProvider } from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import '../../src/theme/tokens.css';
import { NodeViewerFrame } from '../../src/canvas/NodeViewerFrame';
import { Preview } from '../../src/canvas/previews';
import { LagsplatPreview } from '../../src/canvas/LagsplatPreview';
import { CanvasContext } from '../../src/canvas/CanvasContext';

const params = new URLSearchParams(location.search);
const mode = params.get('mode') ?? 'short';

function LayoutFixtureNode({ id }: { id: string }) {
  return (
    <div className="nodrag" style={{ width: 320, padding: 10, background: 'var(--surface-2)' }}>
      <div>{id}</div>
      {id === 'text' ? (
        <Preview baseUrl="/fixture-text" storage="file" spec={{ viewer: 'text', member: null }} />
      ) : id === 'colmap' ? (
        <Preview baseUrl="/fixture-colmap" storage="dir" spec={{ viewer: 'colmap-cams', member: null }} />
      ) : id === 'lagsplat' ? (
        <LagsplatPreview baseUrl="/model" />
      ) : (
        <NodeViewerFrame
          viewer={{
            id: mode === 'tall' ? 'training_diagnostics' : 'custom',
            title: id,
            renderer: 'iframe',
            entry: 'viewer.html',
            default: true,
          }}
          packName="test"
          packVersion="1"
          assignedNodeId="device"
          frames={[]}
          running={mode === 'tall'}
          progress={null}
          workflowViewLoaded
          workflowViewManaged={false}
          sceneUrl={id === 'square' ? '/fixture-square' : undefined}
        />
      )}
    </div>
  );
}

const ids = mode === 'tall' ? ['custom', 'text'] : ['custom', 'lagsplat', 'square', 'colmap'];
const nodes = ids.map((id, i) => ({
  id,
  type: 'frame',
  position: { x: 40 + i * 360, y: 60 },
  data: {},
}));

createRoot(document.getElementById('root')!).render(
  <CanvasContext.Provider value={{ trackpadNavigation: true }}>
    <ReactFlowProvider>
      <div style={{ width: '100vw', height: '100vh' }}>
        <ReactFlow nodes={nodes} nodeTypes={{ frame: LayoutFixtureNode }} minZoom={0.2} maxZoom={3} />
      </div>
    </ReactFlowProvider>
  </CanvasContext.Provider>,
);
