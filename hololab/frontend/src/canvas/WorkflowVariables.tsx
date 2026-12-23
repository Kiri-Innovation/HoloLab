import { int64Value, integerInputValue } from "../exactIntegers";
import { useCallback, useId, useState } from "react";
import type { ComputeNode, VariableDeclaration, VariableDeclarations } from "../wire";
import { newId } from "../newId";
import { PathInput } from "./PathInput";
import { CodeEditor } from "./CodeEditor";
import { WorkflowAddButton, WorkflowPopover } from "./WorkflowPopover";

const variablesOpenPreference = "hololab.canvas.workflowVariablesOpen";

type VariableValues = Record<string, unknown>;
type ChangeVariables = (variables: VariableDeclarations, values: VariableValues, rename?: { from: string; to: string }) => void;

function defaultValueForType(type: VariableDeclaration["type"]): unknown {
  if (type === "path" || type === "string" || type === "code") return "";
  if (type === "bool") return false;
  return null;
}

function isVariableValueValid(type: VariableDeclaration["type"], value: unknown): boolean {
  if (value == null) return true;
  if (type === "path" || type === "string" || type === "code") return typeof value === "string";
  if (type === "bool") return typeof value === "boolean";
  if (type === "int") return int64Value(value) !== undefined;
  return typeof value === "number" && Number.isFinite(value);
}

function variableTypeLabel(type: VariableDeclaration["type"]): string {
  switch (type) {
    case "path": return "路径";
    case "bool": return "布尔值";
    case "int": return "整数";
    case "float": return "浮点数";
    case "string": return "字符串";
    case "code": return "代码字符串";
  }
}

function WorkflowVariableValue({ name, type, value, browseNode, placeholder, readOnly = false, onChange }: {
  name: string; type: VariableDeclaration["type"]; value: unknown; browseNode?: ComputeNode;
  placeholder?: string; readOnly?: boolean; onChange: (value: string | number | boolean | null) => void;
}) {
  const text = String(value ?? "");
  const emit = (next: string | number | boolean | null) => {
    if (!readOnly) onChange(next);
  };
  if (type === "path") return <PathInput name={name} value={text} optional placeholder={placeholder}
    nodeId={browseNode?.node_id ?? null} initialDirectory={browseNode?.workspace_root ?? "/"} onChange={emit} />;
  if (type === "code") return <CodeEditor name={name} value={text} compact rows={2} readOnly={readOnly}
    placeholder={placeholder || "Python 表达式或代码"} onChange={emit} />;
  if (type === "string") return <input aria-label={name} type="text" readOnly={readOnly} disabled={readOnly}
    value={text} placeholder={placeholder} onChange={event => emit(event.target.value)} />;
  if (type === "bool") {
    const checked = value === true;
    return <label className="hl-variable-bool-control" data-readonly={readOnly ? "true" : undefined}>
      <input aria-label={name} type="checkbox" checked={checked} disabled={readOnly}
        onChange={event => emit(event.target.checked)} />
      <span className="hl-variable-bool-state">{checked ? "true" : "false"}</span>
    </label>;
  }
  if (type === "int") return <input aria-label={name} type="text" inputMode="numeric" readOnly={readOnly} disabled={readOnly}
    value={text} placeholder={placeholder} aria-invalid={value != null && int64Value(value) === undefined}
    onChange={event => emit(event.target.value === "" ? null : integerInputValue(event.target.value))} />;
  return <input aria-label={name} type="number" step="any" readOnly={readOnly} disabled={readOnly}
    value={text} placeholder={placeholder} onChange={event => emit(event.target.value === "" ? null : event.target.valueAsNumber)} />;
}

export function WorkflowVariables({ variables, values, browseNodeFor, onChange, caseActions, readOnly = false }: {
  variables: VariableDeclarations; values: VariableValues;
  browseNodeFor: (name: string) => ComputeNode | undefined;
  onChange: ChangeVariables;
  caseActions?: { save: () => void; reload: () => void };
  readOnly?: boolean;
}) {
  const [open, setOpen] = useState(() => {
    try {
      return window.localStorage.getItem(variablesOpenPreference) !== "false";
    } catch {
      return true;
    }
  });
  const [type, setType] = useState<VariableDeclaration["type"]>("path");
  const [editor, setEditor] = useState<{ name: string | null; anchor: HTMLButtonElement } | null>(null);
  const dialogId = useId();
  const closeEditor = useCallback(() => setEditor(null), []);
  const adding = editor?.name === null;
  const declaration = editor?.name ? variables[editor.name] : undefined;
  const safeOnChange: ChangeVariables = (nextVars, nextVals, rename) => {
    if (!readOnly) onChange(nextVars, nextVals, rename);
  };
  return <div className="hl-workflow-variables-panel" data-case-dirty={!!caseActions}>
    <details className="hl-evidence-panel hl-workflow-variables" open={open} onToggle={event => {
      const nextOpen = event.currentTarget.open;
      if (event.target !== event.currentTarget || nextOpen === open) return;
      setOpen(nextOpen);
      try {
        window.localStorage.setItem(variablesOpenPreference, String(nextOpen));
      } catch {
        // The current session still honors the user's choice.
      }
      if (!nextOpen && !adding) closeEditor();
    }}><summary>工作流变量（{Object.keys(variables).length}）</summary>
      <p>当前 Case 的值。声明、默认值与绑定由画布共享。</p>
      {!Object.keys(variables).length && <p>尚未声明变量。添加路径、布尔、数值、字符串或代码变量，供多个参数或 IF 条件共用。</p>}
      <ul className="hl-variable-list">
        {Object.entries(variables).map(([key, variable]) => {
          const expanded = editor?.name === key;
          const local = Object.hasOwn(values, key);
          const effective = local ? values[key] : variable.default;
          return <li className="hl-variable-list-row" key={key}>
            <strong data-tooltip={key} data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">{key}</strong>
            <span className="hl-evidence-muted">{variable.type}</span>
            <div className="hl-variable-inline-value" data-value-source={local ? "local" : "default"}
              title={local ? "本地覆盖值" : "继承共享默认值"}>
              <WorkflowVariableValue name={`${key} 当前值`} type={variable.type} value={effective}
                placeholder={local ? "本地值为空" : "共享默认值为空"}
                readOnly={readOnly}
                browseNode={variable.type === "path" ? browseNodeFor(key) : undefined}
                onChange={value => safeOnChange(variables, {...values, [key]: value})} />
            </div>
            {!readOnly && <button type="button" className="hl-icon-button hl-button--ghost"
              aria-label={`编辑变量 ${key}`} data-tooltip={`编辑变量 ${key}`}
              aria-haspopup="dialog" aria-expanded={expanded} aria-controls={expanded ? dialogId : undefined}
              onClick={event => setEditor(expanded ? null : { name: key, anchor: event.currentTarget })}>⋯</button>}
          </li>;
        })}
      </ul>
    </details>
    {!readOnly && <div className="hl-variable-actions">
      <WorkflowAddButton label="添加变量" expanded={adding} controls={dialogId}
        onClick={event => setEditor(adding ? null : { name: null, anchor: event.currentTarget })} />
      {caseActions && <>
        <VariableAction label="保存 Case 值" icon="save" onClick={caseActions.save} />
        <VariableAction label="重新载入已保存的值" icon="restore" onClick={caseActions.reload} />
      </>}
    </div>}
    {!readOnly && editor && (adding || declaration) && <WorkflowPopover key={editor.name ?? ""} id={dialogId}
      name={editor.name ?? "添加变量"} anchor={editor.anchor}
      closeLabel={adding ? "关闭添加变量" : "关闭变量编辑"} onClose={closeEditor}>
      {close => editor.name !== null && declaration
        ? <WorkflowVariableFields variable={editor.name} declaration={declaration} variables={variables} values={values}
          readOnly={readOnly}
          browseNode={declaration.type === "path" ? browseNodeFor(editor.name) : undefined} onChange={safeOnChange} onFinish={close} />
        : <AddWorkflowVariable variables={variables} initialType={type} onCancel={close} onAdd={(name, nextType, initialDefault) => {
          safeOnChange({...variables, [name]: {type: nextType, description: "", default: initialDefault, case_value_key: newId()}}, values);
          setType(nextType);
          close();
        }} />}
    </WorkflowPopover>}
  </div>;
}

function VariableAction({ label, icon, onClick }: {
  label: string; icon: "save" | "restore"; onClick: () => void;
}) {
  return <button type="button" className="hl-icon-button hl-button--ghost"
    aria-label={label} data-tooltip={label} onClick={onClick}>
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor"
      strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {icon === "save" ? <path d="M3 2.5h8l2.5 2.5v8.5h-11v-11H3Zm2.5 0v4h5v-4M5 13.5v-4h6v4" />
        : <path d="M2.5 7a5.5 5.5 0 1 1 1.2 4.4M2.5 3.5V7H6" />}
    </svg>
  </button>;
}

function AddWorkflowVariable({ variables, initialType, onAdd, onCancel }: {
  variables: VariableDeclarations; initialType: VariableDeclaration["type"];
  onAdd: (name: string, type: VariableDeclaration["type"], initialDefault: unknown) => void; onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [type, setType] = useState(initialType);
  const [defaultBool, setDefaultBool] = useState(false);
  const [error, setError] = useState("");
  return <form className="hl-workflow-add-form" onSubmit={event => {
    event.preventDefault();
    const key = name.trim();
    if (!key || Object.hasOwn(variables, key)) { setError("变量名不能为空或重复"); return; }
    onAdd(key, type, type === "bool" ? defaultBool : defaultValueForType(type));
  }}>
    <label className="hl-variable-row"><span>名称</span>
      <input aria-label="新变量名" placeholder="变量名" value={name} onChange={event => setName(event.target.value)} autoFocus />
    </label>
    <label className="hl-variable-row"><span>类型</span>
      <select aria-label="新变量类型" value={type} onChange={event => setType(event.target.value as VariableDeclaration["type"])}>
        <option value="path">路径</option>
        <option value="bool">布尔</option>
        <option value="int">整数</option>
        <option value="float">浮点数</option>
        <option value="string">字符串</option>
        <option value="code">代码</option>
      </select>
    </label>
    {type === "bool" && <div className="hl-variable-row"><span>共享默认值</span>
      <WorkflowVariableValue name="新变量默认值" type="bool" value={defaultBool}
        onChange={value => setDefaultBool(value === true)} />
    </div>}
    {error && <p role="alert">{error}</p>}
    <div className="hl-evidence-actions">
      <button className="hl-evidence-primary" type="submit">添加变量</button>
      <button type="button" onClick={onCancel}>取消</button>
    </div>
  </form>;
}

export function WorkflowVariableFields({ variable: key, declaration, variables, values, browseNode, readOnly = false, onChange, onFinish }: {
  variable: string; declaration: VariableDeclaration; variables: VariableDeclarations; values: VariableValues;
  browseNode?: ComputeNode; readOnly?: boolean; onChange: ChangeVariables; onFinish: () => void;
}) {
  const [renaming, setRenaming] = useState(false);
  const [newName, setNewName] = useState("");
  const [error, setError] = useState("");
  const hasLocal = Object.hasOwn(values, key);
  const safeOnChange: ChangeVariables = (nextVars, nextVals, rename) => {
    if (!readOnly) onChange(nextVars, nextVals, rename);
  };
  return <>
    <button type="button" disabled={readOnly} onClick={() => { setRenaming(true); setNewName(key); }}>改名</button>
    {renaming && !readOnly && <form className="hl-evidence-actions" onSubmit={e => {
      e.preventDefault(); const to = newName.trim(); if (!to || (to !== key && Object.hasOwn(variables, to))) {
        setError("变量名不能为空或重复");
        return;
      }
      const next = Object.fromEntries(Object.entries(variables).map(([k, v]) =>
        k === key && to !== key ? [to, { ...v, case_value_key: v.case_value_key || key }] : [k, v],
      ));
      const local = {...values};
      if (to !== key) {
        delete local[key];
        if (Object.prototype.hasOwnProperty.call(values, key)) local[to] = values[key];
        else delete local[to];
      }
      safeOnChange(next, local, {from: key, to}); setRenaming(false); setError(""); onFinish();
    }}><input aria-label={`${key} 新名称`} value={newName} onChange={e => setNewName(e.target.value)} autoFocus />
      <button className="hl-evidence-primary" type="submit">保存名称</button><button type="button" onClick={() => { setRenaming(false); setError(""); }}>取消</button></form>}
    <label className="hl-variable-row"><span>类型</span><select aria-label={`${key} 类型`} disabled={readOnly} value={declaration.type} onChange={e => {
      const nextType = e.target.value as VariableDeclaration["type"];
      if (!window.confirm(`修改 ${key} 的类型？已有值将保留，原有绑定可能因类型不匹配而无法执行。`)) return;
      safeOnChange({...variables, [key]: {...declaration, type: nextType}}, values);
    }}><option value="path">路径 · path</option><option value="bool">布尔 · bool</option><option value="int">整数 · int</option><option value="float">浮点数 · float</option><option value="string">字符串 · string</option><option value="code">代码 · code</option></select></label>
    <label className="hl-variable-row"><span>说明</span><input aria-label={`${key} 说明`} readOnly={readOnly} disabled={readOnly} value={declaration.description ?? ""}
      onChange={e => safeOnChange({...variables, [key]: {...declaration, description: e.target.value}}, values)} /></label>
    <div className="hl-variable-row"><span>共享默认值</span>
      <WorkflowVariableValue name={`${key} 默认值`} type={declaration.type} value={declaration.default} browseNode={browseNode} readOnly={readOnly}
        onChange={value => safeOnChange({...variables, [key]: {...declaration, default: value}}, values)} />
    </div>
    {[declaration.default, values[key]].some(value => !isVariableValueValid(declaration.type, value)) &&
      <p role="status">已保留原值（默认值：{String(declaration.default ?? "未提供")}；本地值：{String(values[key] ?? "未提供")}）。请填写{variableTypeLabel(declaration.type)}，或改回原类型。</p>}
    <p>{hasLocal
      ? (declaration.type === "bool" ? "已提供当前 Case 本地值；点击“使用默认值”可恢复继承共享默认值。" : "已提供本地值；清空输入仍保留本地值。")
      : "未提供本地值，执行时使用共享默认值。"}</p>
    <div className="hl-evidence-actions">
      <button type="button" disabled={readOnly || !hasLocal}
        title={hasLocal ? "清除当前 Case 覆盖值并恢复共享默认值" : "当前已使用共享默认值"}
        onClick={event => {
          const popover = event.currentTarget.closest<HTMLElement>(".hl-variable-popover");
          const next = {...values};
          delete next[key];
          safeOnChange(variables, next);
          popover?.focus({ preventScroll: true });
        }}>使用默认值</button>
      <button type="button" className="hl-evidence-delete" disabled={readOnly} onClick={() => {
        if (!window.confirm(`删除变量 ${key} 的共享声明？历史版本仍可读取已有 Case 值。引用它的参数需要重新绑定。`)) return;
        const next = {...variables}, local = {...values}; delete next[key]; delete local[key]; safeOnChange(next, local); onFinish();
      }}>删除声明</button>
    </div>
    {error && <p role="alert">{error}</p>}
  </>;
}
