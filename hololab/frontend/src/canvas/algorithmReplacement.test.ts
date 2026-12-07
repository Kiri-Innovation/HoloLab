import {describe, it, expect} from 'vitest';
import type {CatalogPack, WorkflowGraph} from '../wire';
import {samePorts, replacementBaselineFromGraph, replacementCandidates, replacementCandidatesFromConnections, replacementChoices, replacementDisconnects, replacementParameterChanges, replaceAlgorithm} from './algorithmReplacement';
const pack = (name='demo', version='1.0.0') => ({name, version, manifest_hash:'catalog', inputs:{in:{tags:['image'],arrayed:true,dim_labels:['frame']}}, outputs:{out:{tags:['image']}}, params:{count:{type:'int',default:2},mode:{type:'enum',values:['a','b'],default:'a'},old:{type:'string',default:''}},node_ids:[]} as unknown as CatalogPack);
describe('algorithm replacement',()=>{
  it('compares complete named declarations, not connection compatibility',()=>{
    const a=pack(),b=pack('other'); expect(samePorts(a,b)).toBe(true);
    for (const change of [{scalar:true},{dim_labels:['camera']},{arrayed:false},{tags:['image','extra']},{require_axis_label_match:false}]) {
      expect(samePorts(a,{...b,inputs:{in:{...b.inputs.in,...change}}})).toBe(false);
    }
    expect(samePorts(a,{...b,inputs:{renamed:b.inputs.in}})).toBe(false);
    expect(samePorts(a,{...b,arrayable:true})).toBe(false);
    expect(samePorts(a,{...b,outputs:{out:{...b.outputs.out,preview:{viewer:'image',member:null}}}})).toBe(true);
  });
  it('sorts same algorithm versions first and excludes incompatible packs',()=>{
    expect(replacementCandidates(pack(),[pack('other'),pack('demo','2.0.0'),pack('demo','10.0.0'),{...pack('bad'),inputs:{}}]).map(p=>p.name+'@'+p.version)).toEqual(['demo@10.0.0','demo@2.0.0','other@1.0.0']);
  });
  it('lists loaded rig extraction versions even when the output contract changes', () => {
    const current = {
      ...pack('rig-frame-extraction', '0.1.3'),
      inputs:{capture:{...pack().inputs.in, tags:['rig_capture'], arrayed:false, dim_labels:[]}},
      outputs:{frames:{...pack().outputs.out, arrayed:true, dim_labels:['cam', 'index']}},
    };
    const installed = {...current, name:'kiri/rig-frame-extraction'};
    const compatible = {...installed, version:'0.1.4'};
    const changed = {...installed, version:'0.1.5', outputs:{
      frames:{...current.outputs.frames, tags:['colmap4d-images'], dim_labels:['cam']},
    }};
    const other = {...current, name:'other'};
    const differentNamespace = {...changed, name:'community/rig-frame-extraction'};
    const catalog = [other, compatible, differentNamespace, current, changed, installed];
    const candidates = replacementCandidates(current, catalog);
    expect(replacementChoices(current, catalog, candidates).map(({pack, active, canReplace}) =>
      [pack.version, active, canReplace])).toEqual([
      ['0.1.5', false, true], ['0.1.4', false, true], ['0.1.3', true, false], ['0.1.3', false, true],
    ]);
    expect(replacementChoices(current, catalog, []).map(({canReplace}) => canReplace)).toEqual([true, true, false]);
    const node = {id:'rig', position:{x:0,y:0}, data:{pack:current}};
    expect(replaceAlgorithm(node, changed).data.pack).toBe(changed);
    expect(replaceAlgorithm(node, differentNamespace)).toBe(node);
  });
  it('checks the replacement fan-out and keeps view wires only for declared output handles', () => {
    const current = {...pack(), arrayable:true};
    const target = {...current, version:'2.0.0', outputs:{out:current.outputs.out}};
    const source = {id:'replace', position:{x:0,y:0}, data:{pack:current,arrayed_toggle:true}};
    const replacement = replaceAlgorithm(source, target);
    const sink = {...pack('sink'), inputs:{in:{...pack().inputs.in,dim_labels:['']}}};
    const graph: WorkflowGraph = {nodes:[source, {id:'sink',position:{x:0,y:0},data:{pack:sink}}]
      .map(node => ({id:node.id, position:node.position, algorithm_name:node.data.pack.name,
        algorithm_version:node.data.pack.version, params:{}, assigned_node_id:null})), edges:[
      {id:'typed',source:'replace',sourceHandle:'out',target:'sink',targetHandle:'in'},
      {id:'view-kept',source:'replace',sourceHandle:'out',target:'view',targetHandle:'in'},
      {id:'view-removed',source:'replace',sourceHandle:'gone',target:'view2',targetHandle:'in'},
    ]};
    const ctx = {...graph,catalogByKey:new Map([['sink@1.0.0', sink]])};
    const views = new Set(['view','view2']);
    expect(replacementDisconnects(replacement,ctx,views).map(edge => edge.id)).toEqual(['view-removed']);
    const noFanout = replaceAlgorithm(source,{...target,arrayable:false});
    expect(replacementDisconnects(noFanout,ctx,views).map(edge => edge.id)).toEqual(['typed','view-removed']);
  });
  it('uses complete graph port declarations when the historical pack is gone',()=>{
    const current = {...pack('demo','1.0.0'), manifest_hash:''};
    const portTypes = {schemaVersion:1, inputs:{in:{declaration:{tags:['image'],arrayed:true,scalar:false,dim_labels:['frame'],require_axis_label_match:true}}}, outputs:{out:{declaration:{tags:['image'],arrayed:false,scalar:false,dim_labels:[],dim_labels_drop_outer:0}}}};
    const baseline = replacementBaselineFromGraph(current, portTypes, false, false);
    expect(baseline).not.toBeNull();
    const matching = {...pack('demo','2.0.0'), inputs:{in:{...pack().inputs.in, require_axis_label_match:true}}, outputs:{out:{...pack().outputs.out, dim_labels_drop_outer:0}}};
    expect(replacementCandidates(baseline!, [matching, {...pack('wrong'), outputs:{out:{...pack().outputs.out, arrayed:true, dim_labels:['frame']}}}]).map(p=>p.version)).toEqual(['2.0.0']);
    expect(replacementBaselineFromGraph(current, portTypes, true, false)).toBeNull();
    expect(replacementBaselineFromGraph(current, portTypes, false)).toBeNull();
  });
  it('orders releases before prereleases and migrates effective defaults',()=>{
    expect(replacementCandidates(pack(),[pack('demo','2.0.0-rc.1'),pack('demo','2.0.0'),pack('demo','2.0.0-beta')]).map(p=>p.version)).toEqual(['2.0.0','2.0.0-rc.1','2.0.0-beta']);
    const source={id:'n',position:{x:0,y:0},data:{pack:pack(),params:{},assigned_node_id:null}};
    const target=pack('demo','2');target.params.count.default=99;
    expect((replaceAlgorithm(source,target).data.params as Record<string,unknown>).count).toBe(2);
  });
  it('retains identity, layout, results for drift and compatible values; uses new defaults',()=>{
    const source={id:'semantic-node',position:{x:4,y:9},data:{pack:pack(),params:{count:12,mode:'b',old:'remove'},assigned_node_id:'device',previews:{out:{snapshot_id:'historical'}}}};
    const target={...pack('demo','2'),params:{count:{type:'float',default:3},mode:{type:'enum',values:['a'],default:'a'},new:{type:'bool',default:true}}} as unknown as CatalogPack;
    const result=replaceAlgorithm(source,target);
    expect(result.id).toBe(source.id);expect(result.position).toEqual(source.position);
    expect(result.data.params).toEqual({count:12,mode:'a',new:true});
    expect(result.data.previews).toEqual(source.data.previews);
    expect(source.data.params.old).toBe('remove');
    expect(replaceAlgorithm(source,{...target,name:'other',outputs:{}})).toBe(source);
  });
  it('translates frame-extraction skip while preserving the old extraction stride',()=>{
    const old={...pack('builtin/frame-extraction','0.2.1'),arrayable:true,params:{skip:{type:'int',default:1,min:1}}} as unknown as CatalogPack;
    const target={...old,version:'0.2.2',params:{skip:{type:'int',default:0,min:0}}} as unknown as CatalogPack;
    const source={id:'fx',position:{x:0,y:0},data:{pack:old,replacementBaseline:old,params:{skip:1},assigned_node_id:null}};
    expect(replacementParameterChanges(source,target)).toEqual([{name:'skip',from:1,to:0,reason:'保持抽帧行为'}]);
    expect((replaceAlgorithm(source,target).data.params as Record<string,unknown>).skip).toBe(0);
    const legacyZero={...source,data:{...source.data,params:{skip:0}}};
    expect(replacementParameterChanges(legacyZero,target)).toEqual([{name:'skip',from:0,to:0,reason:'全量，语义已升级'}]);
    expect((replaceAlgorithm(legacyZero,target).data.params as Record<string,unknown>).skip).toBe(0);
  });
  it('offers a clearly weaker replacement only when every connected port is compatible',()=>{
    const historical={...pack('community/images-array-source'),inputs:{},outputs:{images:{tags:['image'],arrayed:false,scalar:false}},params:{}} as unknown as CatalogPack;
    const builtin={...historical,name:'builtin/images-array-source',version:'0.1.1',inputs:{optional:{tags:['float'],required:false}}} as unknown as CatalogPack;
    const wrongName={...builtin,name:'builtin/wrong',outputs:{other:builtin.outputs.images}} as unknown as CatalogPack;
    const wrongType={...builtin,name:'builtin/wrong-type',outputs:{images:{...builtin.outputs.images,tags:['video']}}} as unknown as CatalogPack;
    const consumer={...pack('sink'),inputs:{images:{tags:['image'],arrayed:false,scalar:false,required:true}},outputs:{},params:{}} as unknown as CatalogPack;
    const graph: WorkflowGraph={nodes:[
      {id:'source',algorithm_name:'source',algorithm_version:'1.0.0',position:{x:0,y:0},params:{},assigned_node_id:null},
      {id:'historical',algorithm_name:'community/images-array-source',algorithm_version:'0.1.1',position:{x:0,y:0},params:{},assigned_node_id:null},
      {id:'sink',algorithm_name:'sink',algorithm_version:'1.0.0',position:{x:0,y:0},params:{},assigned_node_id:null},
    ],edges:[{id:'edge',source:'historical',sourceHandle:'images',target:'sink',targetHandle:'images'}]};
    expect(replacementCandidatesFromConnections('historical',graph,[builtin,wrongName,wrongType,consumer]).map(p=>p.name)).toEqual(['builtin/images-array-source']);
    const node={id:'historical',position:{x:4,y:9},data:{pack:historical,replacementBaseline:historical,replacementMode:'connections' as const,params:{},assigned_node_id:null}};
    expect((replaceAlgorithm(node,builtin,true).data as any).pack.name).toBe('builtin/images-array-source');
    expect((replaceAlgorithm(node,builtin).data as any).pack.name).toBe('community/images-array-source');
  });
  it('does not infer a replacement from a node with no observed ports',()=>{
    const historical={...pack('community/gone'),inputs:{},outputs:{images:{tags:['image']}},params:{}} as unknown as CatalogPack;
    const graph: WorkflowGraph={nodes:[{id:'gone',algorithm_name:'community/gone',algorithm_version:'1.0.0',position:{x:0,y:0},params:{},assigned_node_id:null}],edges:[]};
    expect(replacementCandidatesFromConnections('gone',graph,[historical,{...historical,name:'builtin/gone'}])).toEqual([]);
  });
});
