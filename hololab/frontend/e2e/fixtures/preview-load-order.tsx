import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ReactFlowProvider } from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import '../../src/theme/tokens.css';
import { SnapshotCanvas } from '../../src/canvas/SnapshotCanvas';
import { getHandle } from '../../src/api';
import {
  computePreviewNodeOrder,
  previewWorkPriority,
  setActiveHandlePriorities,
} from '../../src/canvas/previewLoadOrder';
import type { CatalogPack, SnapshotDetail } from '../../src/wire';

const pack: CatalogPack = {
  name: 'test/stage',
  version: '1.0.0',
  manifest_hash: 'm1',
  node_ids: ['n1'],
  description: 'stage',
  category: ['test'],
  docs: null,
  source_entry: null,
  params: {},
  inputs: {
    in: { tags: ['image'], storage: 'file', required: false, description: null },
    in2: { tags: ['image'], storage: 'file', required: false, description: null },
  },
  outputs: {
    out: {
      tags: ['image'],
      storage: 'file',
      preview: { viewer: 'image', member: null },
      description: null,
    },
  },
};

const mkNode = (id: string, x: number, y: number, previewOpen = true) => ({
  id,
  algorithm_name: 'test/stage',
  algorithm_version: '1.0.0',
  position: { x, y },
  params: {},
  preview_open: previewOpen ? 'out' : null,
});

const mkJob = (id: string) => ({
  job_id: `job-${id}`,
  snapshot_id: 'snap-1',
  graph_node_id: id,
  algorithm_name: 'test/stage',
  algorithm_version: '1.0.0',
  state: 'done',
  output_handles: { out: `h-${id}` },
  created_ts: 1,
  started_ts: 1,
  updated_ts: 2,
  node_id: 'n1',
  parent_job_id: null,
  shard_element_id: null,
});

function buildScenario(scenario: string): SnapshotDetail {
  if (scenario === 'diamond') {
    // Deliberately list upstream-first in graph.nodes to prove ordering is NOT source-order!
    const nodes = [
      mkNode('root', 0, 120),
      mkNode('mid_top', 320, 0),
      mkNode('mid_bot', 320, 260),
      mkNode('final', 680, 120),
      mkNode('side_leaf', 420, 460),
      { id: 'view_final', kind: 'view', title: 'observe', position: { x: 1020, y: 120 } },
    ];
    const edges = [
      { id: 'e1', source: 'root', sourceHandle: 'out', target: 'mid_top', targetHandle: 'in' },
      { id: 'e2', source: 'root', sourceHandle: 'out', target: 'mid_bot', targetHandle: 'in' },
      { id: 'e3', source: 'mid_top', sourceHandle: 'out', target: 'final', targetHandle: 'in' },
      { id: 'e4', source: 'mid_bot', sourceHandle: 'out', target: 'final', targetHandle: 'in2' },
      { id: 'e5', source: 'root', sourceHandle: 'out', target: 'side_leaf', targetHandle: 'in' },
      { id: 'e6', source: 'final', sourceHandle: 'out', target: 'view_final', targetHandle: 'in' },
    ];
    return {
      snapshot_id: 'snap-diamond',
      workflow_id: 'wf-1',
      created_ts: 1,
      graph: { nodes, edges } as SnapshotDetail['graph'],
      jobs: ['root', 'mid_top', 'mid_bot', 'final', 'side_leaf'].map(mkJob) as SnapshotDetail['jobs'],
    };
  }

  if (scenario === 'cycle') {
    const nodes = [
      mkNode('cyc_a', 100, 300),
      mkNode('cyc_b', 300, 300),
      mkNode('solo', 800, 300),
      mkNode('src', 0, 0),
      mkNode('sink', 400, 0),
    ];
    const edges = [
      { id: 'c1', source: 'cyc_a', sourceHandle: 'out', target: 'cyc_b', targetHandle: 'in' },
      { id: 'c2', source: 'cyc_b', sourceHandle: 'out', target: 'cyc_a', targetHandle: 'in' },
      { id: 'c3', source: 'sink', sourceHandle: 'out', target: 'sink', targetHandle: 'in' },
      { id: 'c4', source: 'ghost', sourceHandle: 'out', target: 'sink', targetHandle: 'in2' },
      { id: 'c5', source: 'src', sourceHandle: 'out', target: 'sink', targetHandle: 'in' },
    ];
    return {
      snapshot_id: 'snap-cycle',
      workflow_id: 'wf-1',
      created_ts: 1,
      graph: { nodes, edges } as SnapshotDetail['graph'],
      jobs: ['cyc_a', 'cyc_b', 'solo', 'src', 'sink'].map(mkJob) as SnapshotDetail['jobs'],
    };
  }

  // Long chain (10 stages + branch) listed upstream-first!
  const nodes = [];
  const edges = [];
  for (let i = 0; i < 10; i += 1) {
    nodes.push(mkNode(`s${i}`, i * 260, 0));
    if (i > 0) {
      edges.push({ id: `el-${i}`, source: `s${i - 1}`, sourceHandle: 'out', target: `s${i}`, targetHandle: 'in' });
    }
  }
  nodes.push(mkNode('branch_leaf', 900, 260));
  edges.push({ id: 'eb-1', source: 's2', sourceHandle: 'out', target: 'branch_leaf', targetHandle: 'in' });
  return {
    snapshot_id: 'snap-long',
    workflow_id: 'wf-1',
    created_ts: 1,
    graph: { nodes, edges } as SnapshotDetail['graph'],
    jobs: nodes.map((n) => mkJob(n.id)) as SnapshotDetail['jobs'],
  };
}

function Harness() {
  const scenario = new URLSearchParams(location.search).get('scenario') || 'diamond';
  const [snapshot] = useState(() => buildScenario(scenario));

  // Expose helper for dynamic topology mutation + reprioritization verification
  (window as unknown as Record<string, unknown>).__triggerDynamicLeaf = () => {
    const dynNodes = [
      { id: 'old_root', position: { x: 0, y: 0 }, previewOpen: true },
      { id: 'old_mid', position: { x: 200, y: 0 }, previewOpen: true },
      { id: 'new_leaf', position: { x: 400, y: 0 }, previewOpen: true },
    ];
    const dynEdges = [
      { source: 'old_root', target: 'old_mid' },
      { source: 'old_mid', target: 'new_leaf' },
    ];
    const order = computePreviewNodeOrder(dynNodes, dynEdges);
    setActiveHandlePriorities([
      ['h-dyn-root', previewWorkPriority({ graphNodeId: 'old_root' }, order)],
      ['h-dyn-mid', previewWorkPriority({ graphNodeId: 'old_mid' }, order)],
      ['h-dyn-leaf', previewWorkPriority({ graphNodeId: 'new_leaf' }, order)],
    ]);
    // Enqueue root & mid first, then dynamically add new_leaf while root is in flight!
    const pRoot = getHandle('h-dyn-root', false, 10);
    const pMid1 = getHandle('h-dyn-mid-a', false, 8);
    const pMid2 = getHandle('h-dyn-mid-b', false, 6);
    const pLeaf = getHandle('h-dyn-leaf', false, previewWorkPriority({ graphNodeId: 'new_leaf' }, order));
    return Promise.allSettled([pRoot, pMid1, pMid2, pLeaf]);
  };

  return (
    <ReactFlowProvider>
      <div style={{ width: '100vw', height: '100vh' }}>
        <SnapshotCanvas
          snapshot={snapshot}
          catalog={[pack]}
          selectedGraphNodeId={null}
          onSelectionChange={() => {}}
          selectedEdgeId={null}
          onEdgeSelectionChange={() => {}}
        />
      </div>
    </ReactFlowProvider>
  );
}

createRoot(document.getElementById('root')!).render(<Harness />);
