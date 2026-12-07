import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import type { CatalogPack, GraphEdge } from '../wire';
import { replacementChoices } from './algorithmReplacement';
import './algorithmReplacement.css';

export function AlgorithmReplacementDialog({current, catalog, candidates, unavailableReason, basis, notice, getDisconnects, onSelect, onClose}: {
  current: CatalogPack; catalog: CatalogPack[]; candidates: CatalogPack[]; unavailableReason?: string; basis?: string; notice?: string; getDisconnects: (pack: CatalogPack) => GraphEdge[] | null; onSelect: (pack: CatalogPack) => void; onClose: () => void;
}) {
  const [query, setQuery] = useState('');
  const [pending, setPending] = useState<CatalogPack | null>(null);
  const disconnects = pending ? getDisconnects(pending) : null;
  const choose = (pack: CatalogPack) => {
    const edges = getDisconnects(pack);
    if (!edges) return;
    if (edges.length) setPending(pack);
    else onSelect(pack);
  };
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { dialog.current?.showModal(); }, []);
  const shown = replacementChoices(current, catalog, candidates)
    .filter(({pack}) => `${pack.name}@${pack.version}`.toLowerCase().includes(query.toLowerCase()));
  return createPortal(<dialog ref={dialog} className="hl-algorithm-replacement" aria-labelledby="replacement-title"
    onCancel={event => { event.preventDefault(); onClose(); }} onClick={event => {if (event.target === dialog.current) onClose();}}>
    <header><h2 id="replacement-title">替换为算法</h2><button type="button" aria-label="关闭" onClick={onClose}>×</button></header>
    {pending ? <section aria-label="确认断开连线">
      <p>{pending.name}@{pending.version}</p>
      {disconnects ? <>
        <p>替换将断开 {disconnects.length} 条连线。</p>
        <ul className="hl-algorithm-replacement-list">
          {disconnects.map(edge => <li key={edge.id}>{edge.source}.{edge.sourceHandle} → {edge.target}.{edge.targetHandle}</li>)}
        </ul>
        <button type="button" onClick={() => onSelect(pending)}>确认替换</button>
      </> : <p>目标版本已不可用。</p>}
      <button type="button" onClick={() => setPending(null)}>取消</button>
    </section> : <>
      {basis && <p>{basis}</p>}
      {notice && <p>{notice}</p>}
      {unavailableReason && <p>{unavailableReason}</p>}
      <input autoFocus aria-label="搜索算法" placeholder="搜索算法名或版本" value={query} onChange={event => setQuery(event.target.value)} />
      <div className="hl-algorithm-replacement-list">
        {shown.map(({pack, active, canReplace}) => (
          <button key={`${pack.name}@${pack.version}`} type="button" disabled={!canReplace} onClick={() => choose(pack)}>
            <span className="hl-algorithm-replacement-candidate">
              <span className="hl-algorithm-replacement-identity" title={`${pack.name}@${pack.version}`}>
                <span className="hl-algorithm-replacement-name">{pack.name}</span> <small>@{pack.version}</small>
              </span>
              {active && <small>当前</small>}
            </span>
          </button>
        ))}
        {!shown.length && (query ? <p>未找到匹配的算法</p> : !unavailableReason && <p>无相同输入输出的算法</p>)}
      </div>
    </>}
  </dialog>, document.body);
}
