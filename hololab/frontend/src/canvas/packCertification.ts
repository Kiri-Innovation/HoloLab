import { canonicalPackageName } from "../packageIdentity";
import type { CatalogPack } from "../wire";
import { ASSEMBLE } from "./assembly";
import { isIfName } from "./conditional";
import { isConstantName } from "./constants";
import { isPortalName } from "./portals";

export type PackCertification = "builtin" | "community" | null;

// Keep in sync with OFFICIAL_REGISTRY in hololab/pack_registry.py.
const OFFICIAL_REGISTRY = "https://packs.xenotech.studio/";

/** Authentic HoloLab-shipped intrinsic identities (closed set, not arbitrary names). */
export function isBuiltinIntrinsicName(name?: string | null): boolean {
  if (!name) return false;
  return isIfName(name) || isConstantName(name) || isPortalName(name) || name === ASSEMBLE;
}

/** Built-in packs and intrinsics ship with HoloLab. Other packs must match an active official release. */
export function packCertification(
  pack: Pick<CatalogPack, "name" | "central"> & Partial<Pick<CatalogPack, "manifest_hash">>,
): PackCertification {
  if (isBuiltinIntrinsicName(pack.name)) return "builtin";
  const name = canonicalPackageName(pack.name);
  if (name.startsWith("builtin/")) {
    // Missing/uninstalled stub packs or hash mismatches must never appear certified.
    if (pack.manifest_hash === "" || pack.central?.state === "differs") return null;
    return "builtin";
  }
  // The gateway compares the local and registry hashes for the same canonical name and version.
  const { central } = pack;
  if (
    central?.state === "identical" &&
    central.source === OFFICIAL_REGISTRY &&
    central.yanked === false &&
    central.stale === false
  ) return "community";
  return null;
}

export function certificationMessage(certification: Exclude<PackCertification, null>): string {
  return certification === "builtin"
    ? "已发布（随 HoloLab 内置）"
    : "社区发行版本：与注册表发布内容一致，结果可复现";
}
