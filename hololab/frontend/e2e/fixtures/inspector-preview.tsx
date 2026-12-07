import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import {ReactFlow, ReactFlowProvider} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import '../../src/styles.css';
import '../../src/canvas/inspector.css';
import {AlgorithmNode, type AlgorithmNodeData} from '../../src/canvas/AlgorithmNode';
import {InspectorPreview} from '../../src/canvas/InspectorPreview';
import {SnapshotNodeInspector} from '../../src/canvas/SnapshotNodeInspector';
import {NodeInspector} from '../../src/canvas/NodeInspector';
import {CanvasContext} from '../../src/canvas/CanvasContext';
import {SnapshotCanvas} from '../../src/canvas/SnapshotCanvas';
import type {SnapshotDetail} from '../../src/wire';
const query=new URLSearchParams(location.search);
const mode=query.get('mode') || 'default';
document.documentElement.dataset.theme=query.get('theme') || 'light';
const custom=['custom','hidden','legacy'].includes(mode);
const pack:any={name:'preview-test',version:'1.0.0',node_ids:['compute'],manifest_hash:'fixture',description:'Preview policy regression fixture',params:{amount:{type:'int',default:1}},inputs:{},outputs:{result:{tags:mode==='unsupported'?['opaque']:['image'],arrayed:false,dim_labels:[],preview:mode==='unsupported'?null:{viewer:'image',member:null,options:{image_type:true}}}},...(custom?{node_viewers:[{id:'custom',entry:'viewer.html',default:true}]}:{}),...(mode==='legacy'?{}:{hide_default_output_previews:mode==='hidden'})};
const target:any={handle_id:'image',port_name:'result',proxy_url:'/fixture-image.svg',node_id:'compute',storage:'file',absolute_path:'/example/output.svg',deleted:false,tags:mode==='unsupported'?['opaque']:['image'],arrayed:false,dim_labels:[],dim_sizes:[],preview:mode==='unsupported'?null:{viewer:'image',member:null,options:{image_type:true}}};
if(mode==='type-viewer'){
 target.preview={viewer:'iframe',member:null,entry:'/api/types/custom/assets/viewer/index.html?v=fixture'};
 pack.outputs.result.preview=target.preview;
}
if(mode==='sequence'){
 Object.assign(target,{proxy_url:'/proxy/compute/overlay',storage:'dir',absolute_path:'/example/overlay',arrayed:true,dim_labels:['frame'],dim_sizes:[50],preview:{viewer:'image',member:null,options:{image_type:true}}});
 Object.assign(pack.outputs.result,{arrayed:true,dim_labels:['frame']});
}
if(['text','splatv','video','splatv-text'].includes(mode)){
 const viewer=mode==='splatv-text'?'text':mode;
 const tag=mode==='splatv-text'?'splatv':mode;
 Object.assign(target,mode==='splatv-text'
  ? {proxy_url:'/proxy/compute/result/output.splatv',storage:'file',tags:[tag],preview:{viewer,member:null}}
  : {proxy_url:'/proxy/compute/result',storage:'dir',tags:[tag],preview:{viewer,member:'output.'+tag}});
 pack.outputs.result.tags=[tag];
}
const data:AlgorithmNodeData={pack,assigned_node_id:'compute',previews:mode==='empty'?{}:{result:target},previewOpen:'result'};
const graphNode:any={id:'n',algorithm_name:pack.name,algorithm_version:pack.version,position:{x:50,y:50},params:{amount:1},assigned_node_id:'compute',preview_open:'result'};
const snapshot:any={snapshot_id:'historical',workflow_id:'fixture',created_ts:1,graph:{nodes:[graphNode],edges:[]},jobs:[{input_handles:{},job_id:'historical-job',graph_node_id:'n',state:'done',algorithm_name:pack.name,algorithm_version:pack.version,params:{},output_handles:{result:'snapshot-image'}}]};
const nodeTypes={algorithm:AlgorithmNode};
const catalog=[pack];
const snapshotMode = mode === 'snapshot' || mode === 'snapshot-node-viewer';
if (mode === 'snapshot-node-viewer') {
 snapshot.snapshot_cosmetics_atomic = !query.has('legacyGateway');
 pack.node_viewers = [{id:'splatv_scene',entry:'viewer.html',default:true}];
 pack.hide_default_output_previews = true;
 graphNode.preview_open = query.get('previewOpen');
}
function Fixture(){
 const [selected,setSelected]=useState<string|null>('n');
 const [preview,setPreview]=useState<{snapshotId:string;nodeId:string;data:AlgorithmNodeData}|null>(null);
 return <CanvasContext.Provider value={{workflow_id:'fixture',workflow_name:'Fixture',computeNodesById:{},hydrating:false}}>
 <div style={{display:'grid',gridTemplateColumns:'minmax(0,1fr) minmax(0,350px)',height:'100vh'}}>
 <ReactFlowProvider>{snapshotMode?<SnapshotCanvas snapshot={snapshot as SnapshotDetail} catalog={catalog} selectedGraphNodeId={selected} onSelectionChange={setSelected} selectedEdgeId={null} onEdgeSelectionChange={()=>{}} onPreviewData={setPreview}/>:<ReactFlow nodes={[{id:'n',type:'algorithm',position:{x:50,y:50},data}]} nodeTypes={nodeTypes}/>}</ReactFlowProvider>
 <ReactFlowProvider><aside className="hl-inspector-sidebar"><div className="hl-sidebar-content">{snapshotMode
 ? <SnapshotNodeInspector graphNodeId={selected} pack={pack} job={snapshot.jobs[0]} preview={preview&&<InspectorPreview data={preview.data}/>}/>
 : <NodeInspector selected={graphNode} pack={pack} onChange={()=>{}} onParamsChange={()=>{}} preview={<InspectorPreview data={data}/>}/>}</div></aside></ReactFlowProvider>
 </div></CanvasContext.Provider>;
}
createRoot(document.getElementById('root')!).render(<Fixture/>);
