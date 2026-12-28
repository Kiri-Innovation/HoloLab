import { int64Value } from "../exactIntegers";
import type { CatalogPack, ParamSpec, VariableDeclarations } from "../wire";
import { matchingVariables, parameterEditorValue, type PackParameterRow } from "./PackParameterField";
import { sameParameterValue } from "./parameterDifferences";

export interface ParameterGroupSection {
  id: string;
  title: string;
  description: string | null;
  collapsed: boolean;
  unknown: boolean;
  rows: PackParameterRow[];
}

export interface GroupedParameterRows {
  grouped: boolean;
  ungrouped: PackParameterRow[];
  sections: ParameterGroupSection[];
}

function rowGroupId(pack: CatalogPack, row: PackParameterRow): string | null {
  for (const name of row.names) {
    const raw = pack.params[name]?.group;
    if (typeof raw === "string" && raw.trim()) return raw.trim();
  }
  return null;
}

/**
 * Partition flat parameter rows into ordered presentation sections.
 *
 * Legacy packs without ``param_groups`` or per-parameter ``group`` metadata
 * return ``grouped: false`` so callers preserve exact flat rendering.
 * Mixed-version payloads with unknown group IDs never drop parameters: they
 * render in an expanded fallback section using the group ID as title.
 */
export function groupParameterRows(
  pack: CatalogPack,
  rows: PackParameterRow[],
): GroupedParameterRows {
  const declared = Array.isArray(pack.param_groups) ? pack.param_groups : [];
  const hasGroupRef = rows.some((row) => rowGroupId(pack, row) !== null);
  if (declared.length === 0 && !hasGroupRef) {
    return { grouped: false, ungrouped: rows, sections: [] };
  }

  const declaredIds = new Set(declared.map((g) => g.id));
  const buckets = new Map<string, PackParameterRow[]>();
  const unknownOrder: string[] = [];
  const ungrouped: PackParameterRow[] = [];

  for (const row of rows) {
    const gid = rowGroupId(pack, row);
    if (!gid) {
      ungrouped.push(row);
      continue;
    }
    let list = buckets.get(gid);
    if (!list) {
      list = [];
      buckets.set(gid, list);
      if (!declaredIds.has(gid)) unknownOrder.push(gid);
    }
    list.push(row);
  }

  const sections: ParameterGroupSection[] = [];
  for (const group of declared) {
    const groupRows = buckets.get(group.id);
    if (!groupRows?.length) continue;
    sections.push({
      id: group.id,
      title: group.title || group.id,
      description: group.description?.trim() ? group.description.trim() : null,
      collapsed: group.collapsed === true,
      unknown: false,
      rows: groupRows,
    });
  }

  for (const unknownId of unknownOrder) {
    const groupRows = buckets.get(unknownId);
    if (!groupRows?.length) continue;
    sections.push({
      id: unknownId,
      title: unknownId,
      description: null,
      collapsed: false,
      unknown: true,
      rows: groupRows,
    });
  }

  return { grouped: sections.length > 0, ungrouped, sections };
}

function scalarValueError(spec: ParamSpec, value: unknown): string | null {
  if (value === null || value === undefined || value === "") {
    if (spec.optional) return null;
    if (spec.type === "int" || spec.type === "float") return "缺少数值";
    if (spec.type === "path") return "缺少必填路径";
    if (spec.type === "enum") {
      return (spec.values ?? []).includes(value as string | number) ? null : "选项无效";
    }
    return null;
  }

  if (spec.type === "int") {
    const parsed = int64Value(value);
    if (parsed === undefined) return "无效整数";
    if (spec.min != null && Number.isSafeInteger(spec.min) && parsed < BigInt(spec.min)) {
      return `小于最小值 ${spec.min}`;
    }
    if (spec.max != null && Number.isSafeInteger(spec.max) && parsed > BigInt(spec.max)) {
      return `大于最大值 ${spec.max}`;
    }
    return null;
  }

  if (spec.type === "float") {
    if (typeof value !== "number" || !Number.isFinite(value)) return "无效数值";
    if (spec.min != null && value < spec.min) return `小于最小值 ${spec.min}`;
    if (spec.max != null && value > spec.max) return `大于最大值 ${spec.max}`;
    return null;
  }

  if (spec.type === "enum") {
    const values = spec.values ?? [];
    return values.includes(value as string | number) ? null : "当前值不在可选范围内";
  }

  if (spec.type === "path") {
    if (typeof value !== "string" || (!spec.optional && !value.trim())) return "缺少必填路径";
    return null;
  }

  return null;
}

/**
 * Detect client-visible validation or variable-binding issues for one row so
 * collapsed parameter groups can highlight or auto-expand without hiding errors.
 */
export function parameterRowError(
  pack: CatalogPack,
  params: Record<string, unknown>,
  row: PackParameterRow,
  variables: VariableDeclarations = {},
  bindings?: Record<string, string>,
): string | null {
  for (const name of row.names) {
    const spec = pack.params[name];
    if (!spec) continue;
    const binding = bindings?.[name];
    if (binding !== undefined) {
      if (!binding) return "尚未选择变量";
      const choices = matchingVariables(variables, spec.type);
      if (!choices.includes(binding)) return "绑定变量缺失或类型不匹配";
      continue;
    }

    const value = parameterEditorValue(pack, params, name, row.names.length > 1);
    if (spec.type === "array") {
      if (value == null && spec.optional) continue;
      if (!Array.isArray(value)) return "已保存的值不是数组";
      const elementSpec: ParamSpec = {
        ...spec,
        type: spec.items ?? "string",
        items: null,
        optional: false,
      };
      for (const item of value) {
        const err = scalarValueError(elementSpec, item);
        if (err) return err;
      }
      continue;
    }

    const err = scalarValueError(spec, value);
    if (err) return err;
  }
  return null;
}

/** True when any parameter in the row is bound to a variable or differs from its default. */
export function parameterRowModified(
  pack: CatalogPack,
  params: Record<string, unknown>,
  row: PackParameterRow,
  bindings?: Record<string, string>,
): boolean {
  for (const name of row.names) {
    if (bindings?.[name] !== undefined) return true;
    const spec = pack.params[name];
    if (!spec) continue;
    if (!Object.prototype.hasOwnProperty.call(params, name)) continue;
    const current = parameterEditorValue(pack, params, name, row.names.length > 1);
    const baseline =
      spec.default !== undefined
        ? spec.default
        : spec.type === "array" || spec.type === "list[str]" || spec.type === "list<str>"
          ? []
          : "";
    if (!sameParameterValue(current, baseline)) return true;
  }
  return false;
}
