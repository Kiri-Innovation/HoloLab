import {test,expect} from '@playwright/test';
import fs from 'node:fs';
import { createHash } from 'node:crypto';
test.use({video:'on',viewport:{width:1500,height:1000}});

test('confirms only the incompatible rig extraction wire before replacing', async ({page}) => {
  const old = {name:'rig-frame-extraction', version:'0.1.3', manifest_hash:'rig-013', node_ids:[],
    inputs:{capture:{tags:['rig_capture'], required:true}},
    outputs:{frames:{tags:['image'], arrayed:true, dim_labels:['cam', 'index']}}, params:{}};
  const compatible = {...old, name:'kiri/rig-frame-extraction', version:'0.1.4', manifest_hash:'rig-014'};
  const changed = {...compatible, version:'0.1.5', manifest_hash:'rig-015',
    outputs:{frames:{tags:['colmap4d-images'], arrayed:true, dim_labels:['cam']}}};
  const alternative = {...old, name:'compatible-extraction'};
  const capture = {...old, name:'rig-capture-source', version:'0.1.1', inputs:{}, outputs:{capture:{tags:['rig_capture']}}};
  const sink = {...old, name:'frame-consumer', inputs:{frames:{...old.outputs.frames, required:true}}, outputs:{}};
  const observer = {...sink, name:'rig-observer', inputs:{capture:{tags:['rig_capture'], required:true}}};
  const graph = {nodes:[capture, old, sink, observer].map((pack, index) => ({
    id:pack.name, algorithm_name:pack.name, algorithm_version:pack.version, params:{}, position:{x:index * 360, y:0},
  })), edges:[
    {id:'capture-wire', source:capture.name, sourceHandle:'capture', target:old.name, targetHandle:'capture'},
    {id:'frames-wire', source:old.name, sourceHandle:'frames', target:sink.name, targetHandle:'frames'},
    {id:'unrelated', source:capture.name, sourceHandle:'capture', target:observer.name, targetHandle:'capture'},
  ]};
  let analyzed: typeof graph | undefined;
  const edits: {op:string; id?:string; value?:{algorithm_version?:string}}[][] = [];
  await page.routeWebSocket('**', ws => ws.onMessage(message => {
    const frame = JSON.parse(String(message));
    if (frame.kind === 'workflow_edit') edits.push(frame.payload.ops);
  }));
  await page.route('**/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    let body: unknown = [];
    if (path === '/api/pack-catalog') body = [old, alternative, changed, capture, compatible, sink];
    else if (path.endsWith('/device-bindings')) body = {workflow_id:'rig-replacement', revision:0, bindings:{}};
    else if (path.endsWith('/canvas-state')) body = {canvas_jobs:[], staleness:{}};
    else if (path === '/api/nodes/metrics/history') body = {nodes:{}, sample_interval_s:3};
    else if (path === '/api/workflows/rig-replacement') body = {workflow_id:'rig-replacement', name:'Rig replacement', graph, created_ts:1, updated_ts:1};
    else if (path.endsWith('/analyze')) {
      analyzed = req.postDataJSON().graph;
      body = {revision:'1', graph:analyzed, staleness:{}, diff:[], environment_params:{}, canvas_jobs:[]};
    }
    await route.fulfill({json:body});
  });
  await page.goto('/w/rig-replacement');
  const node = page.locator('.react-flow__node[data-id="rig-frame-extraction"]');
  await node.click({button:'right'});
  await page.getByRole('menuitem',{name:'替换为算法…'}).click();
  const dialog = page.getByRole('dialog');
  const choices = dialog.locator('.hl-algorithm-replacement-list button');
  await expect(choices).toHaveText([
    /@0\.1\.5/, /@0\.1\.4/, /@0\.1\.3.*当前/, /compatible-extraction/,
  ]);
  const search = dialog.getByRole('textbox',{name:'搜索算法'});
  await search.fill('0.1.5');
  await expect(choices).toHaveCount(1);
  await choices.first().click();
  await expect(dialog).toContainText('替换将断开 1 条连线');
  await expect(dialog).toContainText('rig-frame-extraction.frames → frame-consumer.frames');
  await dialog.getByRole('button',{name:'取消', exact:true}).click();
  await expect(node).toContainText('v0.1.3');
  expect(edits).toHaveLength(0);
  await choices.first().click();
  await dialog.getByRole('button',{name:'确认替换'}).click();
  await expect(node).toContainText('v0.1.5');
  await expect.poll(() => analyzed?.nodes.find(node => node.id === old.name)?.algorithm_version).toBe('0.1.5');
  expect(analyzed?.edges).toEqual(graph.edges.filter(edge => edge.id !== 'frames-wire'));
  await expect.poll(() => edits.find(ops => ops.some(op => op.value?.algorithm_version === '0.1.5'))
    ?.filter(op => op.op === 'edge.remove').map(op => op.id)).toEqual(['frames-wire']);

});

for (const known of [true, false]) test(`col4d retains all wires with ${known ? 'ordinary saved ports' : 'unknown baseline'}`, async ({page}) => {
  const name = 'col4d/colmap4d-images-to-images';
  const inputs = {timed_images:{tags:['colmap4d-images'],any_of:[],arrayed:false,storage:'dir',required:true,require_axis_label_match:true}};
  const outputs = {images:{tags:['image'],any_of:[],arrayed:true,storage:'dir',dim_labels:['frame'],dim_labels_from:'axis_labels',dim_labels_drop_outer:0}};
  const old = {name,version:'0.3.0',manifest_hash:'a'.repeat(64),code_sha256:'c'.repeat(64),arrayable:true,inputs,outputs,
    params:{axis_labels:{type:'array',items:'string',default:['frame']}},node_ids:[]};
  const next = {...old,version:'0.3.1',manifest_hash:'b'.repeat(64),code_sha256:'d'.repeat(64),
    params:{...old.params,output_format:{type:'enum',values:['source','png'],default:'source'}}};
  const other = {...next,name:'community/colmap4d-images-to-images',outputs:{}};
  const source = {...old,name:'data-source',inputs:{},outputs:{out:{tags:['colmap4d-images']}},params:{}};
  const sink = {...old,name:'image-sink',inputs:{in:{tags:['image'],arrayed:true,dim_labels:['frame']}},outputs:{},params:{}};
  const declaration_json = JSON.stringify({...old,source:{kind:'catalog'}});
  const graph = {nodes:[source,old,sink].map((pack,index) => ({
    id:`col4d-slot-${index}`,algorithm_name:pack.name,algorithm_version:pack.version,params:{},position:{x:index*360,y:0},
    ...(known && index === 1 ? {
      code_identity:{source:`${name}@0.3.0`,sha256:old.code_sha256,manifest:{sha256:old.manifest_hash}},
      interface_snapshot:{schemaVersion:1,declaration_json,sha256:createHash('sha256').update(declaration_json).digest('hex')},
    } : {}),
  })),edges:[
    {id:'timed',source:'col4d-slot-0',sourceHandle:'out',target:'col4d-slot-1',targetHandle:'timed_images'},
    {id:'images',source:'col4d-slot-1',sourceHandle:'images',target:'col4d-slot-2',targetHandle:'in'},
  ]};
  let analyzed: typeof graph | undefined;
  await page.route('**/openapi.json', route => route.fulfill({json:{
    components:{schemas:{GraphNodeOut:{properties:{interface_snapshot:{}}}}},
  }}));
  await page.routeWebSocket('**', () => {});
  await page.route('**/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    let body: unknown = [];
    if (path === '/api/pack-catalog') body = [source,sink,next,other,...(known ? [old] : [])];
    else if (path.endsWith('/device-bindings')) body = {workflow_id:'col4d-test',revision:0,bindings:{}};
    else if (path.endsWith('/canvas-state')) body = {canvas_jobs:[],staleness:{}};
    else if (path === '/api/nodes/metrics/history') body = {nodes:{},sample_interval_s:3};
    else if (path === '/api/workflows/col4d-test') body = {workflow_id:'col4d-test',name:'Col4d replacement',graph,created_ts:1,updated_ts:1};
    else if (path.endsWith('/analyze')) {
      analyzed = req.postDataJSON().graph;
      body = {revision:'1',graph:analyzed,staleness:{},diff:[],environment_params:{},canvas_jobs:[]};
    }
    await route.fulfill({json:body});
  });
  await page.goto('/w/col4d-test');
  const node = page.locator('.react-flow__node[data-id="col4d-slot-1"]');
  await node.click({button:'right'});
  await page.getByRole('menuitem',{name:'替换为算法…'}).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(other.name)).toHaveCount(0);
  if (known) await expect(dialog.getByText('保存的接口声明不完整或包身份不匹配')).toHaveCount(0);
  else await expect(dialog.getByText('此节点没有可验证的已运行历史接口声明')).toBeVisible();
  await dialog.getByRole('button',{name:`${name} @0.3.1`}).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => analyzed?.nodes.find(node => node.id === 'col4d-slot-1')?.algorithm_version).toBe('0.3.1');
  expect(analyzed?.edges).toEqual(graph.edges);
  const replaced = analyzed?.nodes.find(node => node.id === 'col4d-slot-1');
  expect(replaced?.code_identity).toBeNull();
  expect(JSON.parse(replaced!.interface_snapshot!.declaration_json)).toMatchObject({
    name,version:'0.3.1',manifest_hash:next.manifest_hash,code_sha256:next.code_sha256,
  });
});

for (const delayed of [false, true]) test(`replace algorithm updates analysis, autosave and reload (delayed=${delayed})`,async({page})=>{
  let releaseAnalysis!: () => void;
  const heldAnalysis = new Promise<void>(resolve => { releaseAnalysis = resolve; });
  const param=(type:string,value:unknown,pinned=false)=>({type,default:value,optional:false,description:'Verification parameter',pinned});
  const base={name:'demo',version:'1.0.0',manifest_hash:'test',node_ids:[],description:'Algorithm replacement verification',inputs:{in:{tags:['image']}},outputs:{out:{tags:['image']}},params:{count:param('int',2),remove:param('string','old')}};
  const next={...base,version:'2.0.0',params:{count:param('int',3,true),enabled:param('bool',true,true)}};
  const bad={...base,name:'incompatible',inputs:{in:{tags:['mesh']}}};
  const unique={...base,name:'unique',inputs:{in:{tags:['unique']}}};
  let graph:any={pinned_params:{'demo@1.0.0':['remove']},nodes:[{id:'source',algorithm_name:'demo',algorithm_version:'1.0.0',params:{count:17,remove:'drop'},position:{x:0,y:0}},{id:'target',algorithm_name:'unique',algorithm_version:'1.0.0',params:{},position:{x:400,y:0}}],edges:[{id:'wire',source:'source',sourceHandle:'out',target:'target',targetHandle:'in'}]};
  const initial = structuredClone(graph);
  const analyzed:string[] = [];
  const job={job_id:'done',snapshot_id:'s1',workflow_id:'replace-algorithm',graph_node_id:'source',algorithm_name:'demo',algorithm_version:'1.0.0',params:{count:17,remove:'drop'},state:'done',created_ts:1};
  let version=1;
  await page.routeWebSocket('**',()=>{});
  await page.route('**/api/**',async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;let body:any=[];
    if(path==='/api/pack-catalog')body=[base,next,bad,unique];
    else if(path==='/api/nodes/metrics/history')body={nodes:{},sample_interval_s:3};
    else if(path==='/api/workflows/replace-algorithm')body={workflow_id:'replace-algorithm',name:'Algorithm replacement',graph,created_ts:1,updated_ts:version};
    else if(path==='/api/workflows/replace-algorithm/runs')body=[{snapshot_id:'s1',workflow_id:'replace-algorithm',created_ts:1,node_count:2,job_count:1,state_counts:{done:1},state:'done'}];
    else if(path==='/api/snapshots/s1')body={snapshot_id:'s1',workflow_id:'replace-algorithm',created_ts:1,graph:initial,jobs:[job]};
    else if(path.endsWith('/analyze')) {
      const current=req.postDataJSON().graph, selected=current.nodes[0].algorithm_version;
      analyzed.push(selected);
      const dirty=selected!=='1.0.0';
      if (dirty && delayed) await heldAnalysis;
      body={revision:selected,graph:current,staleness:{source:dirty?{kind:'self_dirty',title:'有效配置与上次运行不同'}:null},diff:dirty?[{description:'版本已变化'}]:[],environment_params:{},canvas_jobs:dirty?[]:[job]};
    }
    else if(path==='/api/workflows'&&req.method()==='POST') {const draft=req.postDataJSON();expect(draft.base_updated_ts).toBe(version);graph=draft.graph;body={workflow_id:'replace-algorithm',updated_ts:++version};}
    await route.fulfill({json:body});
  });
  fs.mkdirSync('/tmp/algorithm-replacement',{recursive:true});
  await page.goto('/w/replace-algorithm');await expect(page.locator('.react-flow__node')).toHaveCount(2);
  const source=page.locator('.react-flow__node[data-id="source"]');
  await expect(source.locator('[data-status-tone="success"]')).toBeVisible();
  await source.click({button:'right'});await page.getByRole('menuitem',{name:'替换为算法…'}).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await expect(page.getByRole('dialog').getByRole('button',{name:/当前/})).toBeDisabled();
  await expect(page.getByRole('dialog').getByText('incompatible')).toHaveCount(0);
  for(const theme of ['light','dark']) {await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.screenshot({path:`/tmp/algorithm-replacement/${theme}-candidates.png`});}
  await page.setViewportSize({width:390,height:844});
  await expect.poll(()=>page.getByRole('dialog').evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true);
  await page.screenshot({path:'/tmp/algorithm-replacement/narrow.png'});
  await page.setViewportSize({width:1500,height:1000});
  await page.getByRole('textbox',{name:'搜索算法'}).fill('2.0');
  await page.getByRole('button',{name:'demo @2.0.0'}).click();
  await expect.poll(()=>analyzed.at(-1)).toBe('2.0.0');
  if (delayed) await expect(source.locator('[data-status-tone="warning"]')).toBeVisible();
  else await expect(source).toContainText('未运行');
  await page.getByRole('tab',{name:'Runs',exact:true}).click();
  await expect(page.getByText('运行将创建新快照',{exact:false})).toBeVisible();
  releaseAnalysis();
  await expect(source).toContainText('未运行');
  await expect.poll(()=>graph.nodes[0].algorithm_version).toBe('2.0.0');
  expect(graph.nodes[0].id).toBe('source');expect(graph.nodes[0].position).toEqual({x:0,y:0});
  expect(graph.nodes[0].params).toEqual({count:17,enabled:true});expect(graph.edges).toHaveLength(1);
  expect(graph.pinned_params).toEqual({'demo@1.0.0':['remove']});
  for(const theme of ['light','dark']) {await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.screenshot({path:`/tmp/algorithm-replacement/${theme}-replaced.png`});}
  await page.reload();await expect(source).toContainText('v2.0.0');await expect(source).toContainText('enabled');
  await page.locator('.react-flow__node[data-id="target"]').click({button:'right'});
  await expect(page.getByRole('menuitem',{name:'替换为算法…'})).toBeDisabled();
  await page.keyboard.press('Escape');
  await source.click({button:'right'});await page.getByRole('menuitem',{name:'创建副本'}).click();await expect(page.locator('.react-flow__node')).toHaveCount(3);
});

test('offers a graph-inferred replacement when a migrated historical pack has no declaration', async ({page}) => {
  const historical = 'community/images-array-source';
  const builtin = {name:'builtin/images-array-source',version:'0.1.1',manifest_hash:'builtin',node_ids:[],description:'Builtin replacement',inputs:{},outputs:{frames:{tags:['image'],arrayed:true,dim_labels:['frame']}},params:{}};
  const consumer = {name:'consumer',version:'1.0.0',manifest_hash:'consumer',node_ids:[],description:'Consumes frames',inputs:{frames:{tags:['image'],arrayed:true,dim_labels:['frame'],required:true}},outputs:{},params:{}};
  let graph:any = {nodes:[
    {id:'source',algorithm_name:historical,algorithm_version:'0.1.1',params:{frames_path:'/readonly'},position:{x:0,y:0}},
    {id:'sink',algorithm_name:'consumer',algorithm_version:'1.0.0',params:{},position:{x:420,y:0}},
  ],edges:[{id:'frames-wire',source:'source',sourceHandle:'frames',target:'sink',targetHandle:'frames'}]};
  let revision = 1;
  await page.routeWebSocket('**',()=>{});
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    let body:any = [];
    if (path === '/api/pack-catalog') body = [builtin, consumer];
    else if (path === '/api/nodes/metrics/history') body = {nodes:{},sample_interval_s:3};
    else if (path === '/api/workflows/connection-inferred') body = {workflow_id:'connection-inferred',name:'Connection inferred',graph,created_ts:1,updated_ts:revision};
    else if (path === '/api/workflows/connection-inferred/runs') body = [];
    else if (path.endsWith('/analyze')) body = {revision:String(revision),graph:req.postDataJSON().graph,staleness:{},diff:[],environment_params:{},canvas_jobs:[]};
    else if (path === '/api/workflows' && req.method() === 'POST') { graph = req.postDataJSON().graph; body = {workflow_id:'connection-inferred',updated_ts:++revision}; }
    await route.fulfill({json:body});
  });
  await page.goto('/w/connection-inferred');
  const source = page.locator('.react-flow__node[data-id="source"]');
  await expect(source).toBeVisible();
  await source.click({button:'right'});
  await page.getByRole('menuitem',{name:'替换为算法…'}).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText('基于图上已使用的连线/内联输入推断（弱保证：未使用端口未验证）')).toBeVisible();
  await expect(dialog.getByRole('button',{name:'builtin/images-array-source @0.1.1'})).toBeVisible();
  await page.screenshot({path:'/tmp/algorithm-replacement/connection-inferred.png'});
  await dialog.getByRole('button',{name:'builtin/images-array-source @0.1.1'}).click();
  await expect.poll(() => graph.nodes[0].algorithm_name).toBe('builtin/images-array-source');
  expect(graph.nodes[0].id).toBe('source');
  expect(graph.edges).toEqual([{id:'frames-wire',source:'source',sourceHandle:'frames',target:'sink',targetHandle:'frames'}]);
});

test('offers a zero-based frame-extraction upgrade for an arrayed legacy node', async ({page}) => {
  const io = {
    inputs: {video_dir: {tags:['video-source'], required:true}},
    outputs: {frame_sequence: {tags:['image'], arrayed:true, dim_labels:['frame'], storage:'dir'}},
  };
  const current = {name:'builtin/frame-extraction', version:'0.2.0', manifest_hash:'fx-020', node_ids:[], description:'Frame extraction', arrayable:true, ...io, params:{skip:{type:'int',default:1,min:1}}};
  const target = {...current, version:'0.2.2', manifest_hash:'fx-022', params:{...current.params, skip:{type:'int',default:0,min:0,description:'0 = 不丢弃任何帧（全量抽帧）；N = 每隔 N 帧取一帧。'}, decode_threads:{type:'int',default:0,min:0}, encode_threads:{type:'int',default:0,min:0}, filter_threads:{type:'int',default:0,min:0}, png_compression:{type:'int',default:1,min:-1}, png_predictor:{type:'enum',default:'sub',values:['none','sub']}}};
  let graph:any = {nodes:[{id:'fx',algorithm_name:current.name,algorithm_version:current.version,params:{skip:0,decode_threads:1,encode_threads:2,filter_threads:1,png_compression:3,png_predictor:'none'},arrayed_toggle:true,position:{x:0,y:0}}],edges:[]};
  await page.routeWebSocket('**',()=>{});
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    let body:any = [];
    if (path === '/api/pack-catalog') body = [current, target];
    else if (path === '/api/nodes/metrics/history') body = {nodes:{},sample_interval_s:3};
    else if (path === '/api/workflows/fx-replace') body = {workflow_id:'fx-replace',name:'FX replacement',graph,created_ts:1,updated_ts:1};
    else if (path === '/api/workflows/fx-replace/runs') body = [];
    else if (path.endsWith('/analyze')) body = {revision:'1',graph:req.postDataJSON().graph,staleness:{fx:{kind:'invalid_params',title:"参数不合法：parameter 'skip': must be >= 1, got 0"}},diff:[],environment_params:{},canvas_jobs:[]};
    else if (path === '/api/workflows' && req.method() === 'POST') { graph = req.postDataJSON().graph; body = {workflow_id:'fx-replace',updated_ts:2}; }
    await route.fulfill({json:body});
  });
  await page.goto('/w/fx-replace');
  const node = page.locator('.react-flow__node[data-id="fx"]');
  await expect(node).toBeVisible();
  await node.dispatchEvent('contextmenu', {bubbles:true, clientX:180, clientY:180, button:2});
  await page.getByRole('menuitem',{name:'替换为算法…'}).dispatchEvent('click');
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('button',{name:'builtin/frame-extraction @0.2.2'})).toBeVisible();
  await expect(dialog.getByText('skip: 0 → 0（全量，语义已升级）')).toHaveCount(0);
  await expect(dialog.getByText('依据本机 builtin/frame-extraction@0.2.0 的完整 I/O 声明')).toHaveCount(0);
  const candidateBoxes = await dialog.locator('.hl-algorithm-replacement-list > button').evaluateAll(rows => rows.map(row => row.getBoundingClientRect()).map(({top, bottom}) => ({top, bottom})));
  expect(candidateBoxes.every((row, index) => index === 0 || row.top >= candidateBoxes[index - 1].bottom)).toBe(true);
  for (const theme of ['light','dark']) {await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.screenshot({path:`/tmp/algorithm-replacement/frame-extraction-022-${theme}.png`});}
  await dialog.getByRole('button',{name:'builtin/frame-extraction @0.2.2'}).click();
  await expect.poll(() => graph.nodes[0].algorithm_version).toBe('0.2.2');
  expect(graph.nodes[0].params.skip).toBe(0);
  await page.getByRole('button',{name:'Help for skip'}).click();
  await expect(page.getByText('0 = 不丢弃任何帧（全量抽帧）；N = 每隔 N 帧取一帧。')).toBeVisible();
  await page.screenshot({path:'/tmp/algorithm-replacement/frame-extraction-022-skip-help.png'});
});

test('treats an empty completed canvas-state selection as stale, not loading', async ({page}) => {
  const pack = {name:'demo',version:'1.0.0',manifest_hash:'demo',node_ids:[],description:'Demo',inputs:{},outputs:{out:{tags:['image']}},params:{}};
  const graph:any = {nodes:[{id:'source',algorithm_name:'demo',algorithm_version:'1.0.0',params:{},position:{x:0,y:0}}],edges:[]};
  const staleness = {source:{kind:'self_dirty',title:'有效配置与上次运行不同'}};
  await page.routeWebSocket('**',()=>{});
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    let body:any = [];
    if (path === '/api/pack-catalog') body = [pack];
    else if (path === '/api/nodes/metrics/history') body = {nodes:{},sample_interval_s:3};
    else if (path === '/api/workflows/empty-canvas-state') body = {workflow_id:'empty-canvas-state',name:'Empty selection',graph,created_ts:1,updated_ts:1};
    else if (path === '/api/workflows/empty-canvas-state/canvas-state') body = {canvas_jobs:[],staleness};
    else if (path === '/api/workflows/empty-canvas-state/runs') body = [];
    else if (path.endsWith('/analyze')) body = {revision:'1',graph:req.postDataJSON().graph,staleness,diff:[],environment_params:{},canvas_jobs:[]};
    await route.fulfill({json:body});
  });
  await page.goto('/w/empty-canvas-state');
  const node = page.locator('.react-flow__node[data-id="source"]');
  await expect(node.locator('[data-status-tone="warning"]')).toBeVisible();
  await expect(node.getByText('读取中…',{exact:true})).toHaveCount(0);
});
