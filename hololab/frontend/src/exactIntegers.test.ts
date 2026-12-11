import { expect, it } from 'vitest';
import { diffDocument, type DocumentState } from './canvas/workflowPatch';
import { int64Value, integerInputValue, parseExactJSON } from './exactIntegers';

it('retains exact JSON integer digits across hydration, position changes and copy', () => {
  const raw = '{"name":"trim","graph":{"nodes":[{"id":"trim","params":{"start":1795750274402236160,"end":1795750276233690624,"small":10}}],"edges":[]}}';
  const base = parseExactJSON(raw) as DocumentState;
  const [trim] = base.graph.nodes;
  expect(trim.params).toEqual({start:'1795750274402236160',end:'1795750276233690624',small:10});
  expect(diffDocument(base, JSON.parse(JSON.stringify(base)))).toEqual([]);
  const drag = structuredClone(base);
  drag.graph.nodes[0].position = {x:50,y:0};
  expect(diffDocument(base, drag).map(op => op.op)).toEqual(['node.pos.set']);
  const copy = structuredClone(base);
  copy.graph.nodes.push({...trim,id:'copy',params:{...trim.params,start:integerInputValue('1795750274402236317')}});
  copy.graph.nodes[0].params.end = integerInputValue('1795750276233690463');
  const [edit, add] = JSON.parse(JSON.stringify(diffDocument(base, copy)));
  expect(edit).toMatchObject({op:'node.map.set',field:'params',key:'end',value:'1795750276233690463'});
  expect(add).toMatchObject({op:'node.add',node:{params:{start:'1795750274402236317',end:'1795750276233690624',small:10}}});
});

it('preserves small numbers, fractions, exponents, and strings while decoding unsafe integers', () => {
  expect(parseExactJSON(String.raw`[9007199254740991,9007199254740992,9007199254740993,-9007199254740993,9223372036854775807,-9223372036854775808,0,-1,1.25,1e18,"quoted \"9223372036854775807\""]`))
    .toEqual([9007199254740991,'9007199254740992','9007199254740993','-9007199254740993',
      '9223372036854775807','-9223372036854775808',0,-1,1.25,1e18,'quoted "9223372036854775807"']);
  expect(integerInputValue('43')).toBe(43);
  expect(int64Value('43')).toBeUndefined();
  expect(integerInputValue('-9223372036854775808')).toBe('-9223372036854775808');
  for (const invalid of ['9223372036854775808','-9223372036854775809','1e3','43.5',' 43','43\n','+43','043','']) {
    expect(int64Value(invalid)).toBeUndefined();
    expect(integerInputValue(invalid)).toBe(invalid);
  }
});
