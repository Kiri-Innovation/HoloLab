import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import {gzipSync} from 'node:zlib';
import { chromium } from 'playwright';

// Run with: node e2e/node-result-cache.mjs <app-build> <colmaputil-build> [splatv-fixture]
const [appBuild, viewerBuild, splatFixture] = process.argv.slice(2);
if (!appBuild || !viewerBuild) throw new Error('Pass the two isolated built static directories.');
const workflow = '11111111-1111-4111-8111-111111111111';
const snapshot = '22222222-2222-4222-8222-222222222222';
const model = '/proxy/fixture/model.ftgs.ply';
const staticModel = '/proxy/fixture/static.ply';
const splatModel = '/proxy/fixture/model.splatv';
const splat = splatFixture && fs.readFileSync(splatFixture);
const names = ['x','y','z','f_dc_0','f_dc_1','f_dc_2','opacity',
  'scale_0','scale_1','scale_2','rot_0','rot_1','rot_2','rot_3',
  'time','log_duration','velocity_0','velocity_1','velocity_2'];
const header = [
  'ply', 'format binary_little_endian 1.0', 'comment ftgs_version 1',
  'comment time_units normalized', 'comment sh_degree 0', 'comment use_velocity 1',
  'comment min_duration 0.02', 'comment opacity_floor 0', 'comment n_frames 10',
  'element vertex 4', ...names.map(name => `property float ${name}`), 'end_header', '',
];
const vertices = Buffer.alloc(4 * names.length * 4);
for (let i = 0; i < 4; i++) {
  const values = { x: i, z: 2, rot_0: 1, scale_0: -2, scale_1: -2,
    scale_2: -2, time: 0.5, log_duration: Math.log(0.2) };
  names.forEach((name, field) => vertices.writeFloatLE(values[name] ?? 0, 4 * (i * names.length + field)));
}
const full = Buffer.concat([Buffer.from(header.join('\n')), vertices]);
const xyz = Buffer.alloc(36); [0,0,0,1,0,0,0,1,0].forEach((x,i)=>xyz.writeFloatLE(x,i*4));
const ply = Buffer.concat([Buffer.from('ply\nformat binary_little_endian 1.0\nelement vertex 3\nproperty float x\nproperty float y\nproperty float z\nend_header\n'),xyz]);
const logs = [];
let mode = 'poison';
const node = (id,url,x) => ({id, algorithm_name:id, algorithm_version:'0.1.0', position:{x,y:60}, params:{}, assigned_node_id:null, preview_open:'out'});
const graph = {nodes:[node('ftgs',model,50),node('static',staticModel,430), ...(splat ? [node('splat',splatModel,810)] : [])],edges:[]};
const pack = (id, viewer) => ({name:id,version:'0.1.0',manifest_hash:'fixture',node_ids:['fixture'],description:id,category:[],inputs:{},outputs:{out:{tags:[viewer],preview:{viewer}}},params:{},arrayable:false});
const job = (id) => ({job_id:'job-'+id,graph_node_id:id,algorithm_name:id,algorithm_version:'0.1.0',snapshot_id:snapshot,workflow_id:workflow,node_id:'fixture',state:'done',created_ts:1,updated_ts:2,parent_job_id:null,output_handles:{out:'handle-'+id}});
const api = {
  ['/api/workflows/'+workflow]: {workflow_id:workflow,name:'Cache test',created_ts:1,updated_ts:1,rev:0,graph},
  ['/api/workflows/'+workflow+'/canvas-state']: {canvas_jobs:[job('ftgs'),job('static'), ...(splat ? [job('splat')] : [])],issues:[],staleness:{},snapshot_id:snapshot},
  ['/api/workflows/'+workflow+'/device-bindings']: {workflow_id:workflow,revision:0,bindings:{}},
  '/api/pack-catalog':[pack('ftgs','ftgsply'),pack('static','ply-3dgs'), ...(splat ? [pack('splat','splatv')] : [])],
  '/api/jobs':[job('ftgs'),job('static'), ...(splat ? [job('splat')] : [])],
  '/api/nodes/metrics/history':{sample_interval_s:5,nodes:{}},
  '/api/artifacts/summary':{total_bytes:0,exclusive_bytes:0,artifact_count:0},
};
for(const [id,url,viewer] of [['ftgs',model,'ftgsply'],['static',staticModel,'ply-3dgs'], ...(splat ? [['splat',splatModel,'splatv']] : [])]){
  const info = {handle_id:'handle-'+id,node_id:'fixture',storage:'file',tags:[viewer],preview:{viewer},proxy_url:url,deleted_ts:null};
  api['/api/handles/handle-'+id]=info;api['/api/handles/handle-'+id+'/summary']=info;
}
const server=http.createServer((req,res)=>{
 const u=new URL(req.url,'http://localhost');
 if(u.pathname.startsWith('/api/')){
  res.setHeader('Content-Type','application/json');res.end(JSON.stringify(api[u.pathname]??[]));return;
 }
 if([model,staticModel,splatModel].includes(u.pathname)){
  const isFtgs=u.pathname===model, bytes=isFtgs?full:u.pathname===splatModel?splat:ply;
  const etag='W/"stable-fixture"';
  const headers={'Cache-Control':'private, no-cache',Vary:'Cookie, Authorization, Accept-Encoding',ETag:etag};
  const status=req.headers.range?206:req.headers['if-none-match']===etag?304:isFtgs&&mode==='error'?503:200;
  logs.push({url:req.url,status,range:req.headers.range,ifNoneMatch:req.headers['if-none-match'],policy:req.headers['cache-control']});
  if (status === 206) {
    const end = Math.min(bytes.length - 1, Number(req.headers.range.split('-')[1]));
    res.writeHead(206, {...headers, 'Cache-Control':'no-store',
      'Content-Range':`bytes 0-${end}/${bytes.length}`, 'Content-Length':end+1});
    res.end(bytes.subarray(0,end+1));
    return;
  }
  if(status!==200){res.writeHead(status,headers);res.end();return;}
  if(isFtgs&&mode==='cut'){res.writeHead(200,{...headers,'Content-Length':bytes.length});res.write(bytes.subarray(0,-1));setTimeout(()=>res.destroy(),100);return;}
  res.writeHead(200,{...headers,'Content-Encoding':'gzip','Content-Type':'application/octet-stream'});
  res.write(gzipSync(isFtgs&&mode==='poison'?bytes.subarray(0,-1):bytes));res.end();return;
 }
 const vendor=u.pathname.startsWith('/colmaputil/');
 const html=u.pathname.startsWith('/w/')?'/index.html':u.pathname;
 const entry=path.join(vendor ? viewerBuild : appBuild, vendor ? html.replace('/colmaputil','') : html);
 try{
  const types={'.html':'text/html','.js':'text/javascript','.css':'text/css'};
  res.setHeader('Content-Type',types[path.extname(entry)]??'application/octet-stream');
  res.end(fs.readFileSync(entry));
 }catch{res.writeHead(404);res.end();}
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const b=await chromium.launch({args:['--no-sandbox','--enable-unsafe-swiftshader','--use-gl=angle','--use-angle=swiftshader']});
const page=await b.newPage({viewport:{width:1440,height:1050}});
page.on('pageerror',e=>console.log('pageerror',e.message));
const n=page.locator('[data-graph-node-id="ftgs"]');
const m=page.locator('[data-graph-node-id="static"]');
const f=n.frameLocator('iframe');
const g=m.frameLocator('iframe');
async function clickRefresh(node){
  const oldFrame = await node.locator('iframe').elementHandle();
  await node.click({button:'right',position:{x:22,y:12}});
  await page.getByRole('menuitem',{name:'刷新结果可视化'}).click({timeout:5000});
  await page.waitForFunction(frame => !frame.isConnected, oldFrame);
  await oldFrame.dispose();
}
const transferred=(url=model)=>logs.filter(x=>x.url===url&&!x.range);
try {
 await page.goto('http://127.0.0.1:'+server.address().port+'/w/'+workflow);
 await f.getByText(/truncated\/trailing payload/).waitFor({timeout:10000});
 await g.locator('.splatv-stats').waitFor({timeout:10000});
 mode='valid';
 await page.reload();
 await f.getByText(/truncated\/trailing payload/).waitFor({timeout:10000});
 const controlRequests=transferred(staticModel).length;
 await clickRefresh(n);
 await f.locator('.splatv-stats').getByText(/4 points/).waitFor({timeout:12000});
 assert.equal(transferred(staticModel).length,controlRequests);
 assert.equal(transferred().filter(x=>x.policy==='no-cache'&&x.status===200).length,1);
 assert.equal(transferred().find(x=>x.policy==='no-cache').ifNoneMatch,undefined);
 await page.reload();
 await f.locator('.splatv-stats').getByText(/4 points/).waitFor({timeout:12000});
 assert.equal(transferred().at(-1).status,304);
 await clickRefresh(m);
 await g.locator('.splatv-stats').getByText(/3 points/).waitFor({timeout:12000});
 const staticRepair = transferred(staticModel).filter(x=>x.policy==='no-cache');
 assert.equal(staticRepair.length,1);
 assert.equal(staticRepair[0].status,200);
 assert.equal(staticRepair[0].ifNoneMatch,undefined);
 for(const fail of ['error','cut','poison']){
  const before = transferred().filter(x=>x.policy==='no-cache').length;
  mode=fail;
  await clickRefresh(n);
  await f.locator('.splatv-download').getByText('加载失败').waitFor({timeout:12000});
  await f.getByText(/^加载失败[:：].*重新获取模型失败/).waitFor({timeout:10000});
  assert.equal(transferred().filter(x=>x.policy==='no-cache').length,before+1);
 }
 mode='valid';
 await clickRefresh(n);
 await f.locator('.splatv-stats').getByText(/4 points/).waitFor({timeout:12000});
 if (splat) {
  const splatNode = page.locator('[data-graph-node-id="splat"]');
  const splatFrame = splatNode.frameLocator('iframe');
  await splatFrame.locator('.splatv-stats').waitFor({timeout:12000});
  await clickRefresh(splatNode);
  await splatFrame.locator('.splatv-stats').waitFor({timeout:12000});
  const repairs = transferred(splatModel).filter(x=>x.policy==='no-cache');
  assert.equal(repairs.length,1);
  assert.equal(repairs[0].status,200);
  assert.equal(repairs[0].ifNoneMatch,undefined);
 }
 console.log('PASS');
} catch(error) {
 console.log((await page.locator('body').innerText()).slice(0,1600));
 for(const frame of page.frames().slice(1))console.log(frame.url(),(await frame.locator('body').innerText().catch(()=>'' )).slice(0,450));
 throw error;
} finally {console.log(JSON.stringify(logs));await b.close();server.close();}
