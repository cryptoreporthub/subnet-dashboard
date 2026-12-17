/**
 * Hop-1 / hop-2 call-graph helpers and head-tree `.py` enumeration completeness (plan §4 v11).
 * Python AST parsing for edges is invoked when file evidence exists; tests inject parse results.
 */

import { spawnSync } from "node:child_process";

export const PREFIX_DEPTH_CAP = 8;

export type Hop = "hop1" | "hop2";

export type ListingRecord = {
  prefix: string;
  paths: string[];
  truncated: boolean;
};

/** Depth of a listing prefix: "" → 0, "a/" → 1. */
export function listingPrefixDepth(prefix: string): number {
  const normalized = prefix.endsWith("/") ? prefix.slice(0, -1) : prefix;
  if (normalized.length === 0) return 0;
  return normalized.split("/").length;
}

export function isPythonPath(path: string): boolean {
  return path.endsWith(".py");
}

/** Infer immediate child directory prefixes from returned paths (path-derived subdivision only). */
export function childPrefixesFromPaths(paths: readonly string[], parentPrefix: string): string[] {
  const base = parentPrefix.length === 0 ? "" : parentPrefix.endsWith("/") ? parentPrefix : `${parentPrefix}/`;
  const seen = new Set<string>();
  for (const raw of paths) {
    const rest = base.length === 0 ? raw : raw.startsWith(base) ? raw.slice(base.length) : "";
    if (rest.length === 0) continue;
    const slash = rest.indexOf("/");
    const seg = slash === -1 ? rest : rest.slice(0, slash + 1);
    if (seg.length === 0) continue;
    const child = `${base}${seg}`.replace(/\/+/g, "/");
    if (child !== base) seen.add(child);
  }
  return [...seen].sort();
}

export type EnumerationState = {
  listings: Map<string, ListingRecord>;
  listingKeysExhausted: boolean;
};

export function createEnumerationState(): EnumerationState {
  return { listings: new Map(), listingKeysExhausted: false };
}

export function recordListing(state: EnumerationState, record: ListingRecord): void {
  const key = record.prefix;
  if (!state.listings.has(key)) {
    state.listings.set(key, { ...record, paths: [...record.paths] });
    return;
  }
  const existing = state.listings.get(key)!;
  const merged = new Set(existing.paths);
  for (const p of record.paths) merged.add(p);
  existing.paths = [...merged];
  existing.truncated = existing.truncated || record.truncated;
}

/**
 * v11: truncated listing at prefix P stays incomplete until a complete listing exists for the same P.
 * Child listings that add no new paths do not clear parent truncation (Replit #7799369081).
 */
export function enumerationIncomplete(state: EnumerationState): boolean {
  for (const rec of state.listings.values()) {
    if (rec.truncated) return true;
  }
  return state.listingKeysExhausted;
}

export function collectCandidatePython(state: EnumerationState): Set<string> {
  const out = new Set<string>();
  for (const rec of state.listings.values()) {
    for (const p of rec.paths) {
      if (isPythonPath(p)) out.add(p);
    }
  }
  return out;
}

/** Concrete-path uncovered hop when eligible paths exist in candidates but are not parsed. */
export type UnresolvedEdge = { fromFile: string; fromLine: number; toSymbol: string; reason: string };

export type CallEdge = { fromFile: string; fromLine: number; toPath: string };

function parentDir(filePath: string): string {
  const i = filePath.lastIndexOf("/");
  return i === -1 ? "" : filePath.slice(0, i + 1);
}

/** Parse Python imports/calls via stdlib `ast` (plan §4 — no regex-only edges). */
export function parsePythonModule(source: string, path: string): { unresolved: UnresolvedEdge[]; edges: CallEdge[] } {
  const script = `
import ast, json, sys
path, src = sys.stdin.read().split("\\0", 1)
out = []
edges = []
def mod_to_path(mod, level=0):
  if not mod:
    return ""
  return mod.replace(".", "/") + ".py"
try:
  tree = ast.parse(src, filename=path)
except SyntaxError as e:
  out.append({"fromFile": path, "fromLine": e.lineno or 1, "toSymbol": "?", "reason": "syntax-error"})
else:
  for node in ast.walk(tree):
    if isinstance(node, ast.ImportFrom):
      target = mod_to_path(node.module or "")
      if target:
        edges.append({"fromFile": path, "fromLine": node.lineno or 1, "toPath": target})
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
      out.append({"fromFile": path, "fromLine": node.lineno or 1, "toSymbol": "getattr", "reason": "dynamic-call"})
    if isinstance(node, ast.Call) and not isinstance(node.func, (ast.Name, ast.Attribute)):
      out.append({"fromFile": path, "fromLine": node.lineno or 1, "toSymbol": "?", "reason": "unresolved-callee"})
sys.stdout.write(json.dumps({"unresolved": out, "edges": edges}))
`;
  const proc = spawnSync("python3", ["-c", script], {
    input: `${path}\0${source}`,
    encoding: "utf8",
    maxBuffer: 2_000_000,
  });
  if (proc.status !== 0 || proc.stdout.length === 0) {
    return { unresolved: [{ fromFile: path, fromLine: 1, toSymbol: "?", reason: "parse-failed" }], edges: [] };
  }
  try {
    const parsed = JSON.parse(proc.stdout) as { unresolved: UnresolvedEdge[]; edges: CallEdge[] };
    return { unresolved: parsed.unresolved ?? [], edges: parsed.edges ?? [] };
  } catch {
    return { unresolved: [{ fromFile: path, fromLine: 1, toSymbol: "?", reason: "parse-failed" }], edges: [] };
  }
}

export function resolveEdgeTarget(fromFile: string, toPath: string): string {
  if (toPath.includes("/")) return toPath;
  return `${parentDir(fromFile)}${toPath}`;
}

type HopBucket = {
  diffEvidence: Record<string, unknown>;
  callEdges: unknown[];
  unresolvedEdges: unknown[];
  parsedPythonPaths: Set<string>;
  candidatePythonPaths: Set<string>;
  hop1Eligible: Set<string>;
  hop2Eligible: Set<string>;
  stats: { eligibleCount: number; hop2EligibleCount: number; hop2ScannedCount: number; unresolvedEdgeCount: number };
};

export function refreshHopEligibility(bucket: HopBucket): void {
  const changed = new Set<string>();
  for (const p of Object.keys(bucket.diffEvidence)) {
    if (isPythonPath(p)) changed.add(p);
  }
  const hop1 = new Set<string>();
  const hop2 = new Set<string>();
  for (const raw of bucket.callEdges) {
    const e = raw as CallEdge;
    const target = resolveEdgeTarget(e.fromFile, e.toPath);
    if (changed.has(target) && isPythonPath(e.fromFile)) hop1.add(e.fromFile);
  }
  for (const raw of bucket.callEdges) {
    const e = raw as CallEdge;
    const target = resolveEdgeTarget(e.fromFile, e.toPath);
    if (hop1.has(target) && isPythonPath(e.fromFile)) hop2.add(e.fromFile);
  }
  bucket.hop1Eligible = hop1;
  bucket.hop2Eligible = hop2;
  bucket.stats.hop2EligibleCount = hop2.size;
  bucket.stats.hop2ScannedCount = [...hop2].filter((p) => bucket.parsedPythonPaths.has(p)).length;
  bucket.stats.eligibleCount = changed.size + hop1.size;
  bucket.stats.unresolvedEdgeCount = bucket.unresolvedEdges.length;
}

/** Record AST parse, static edges, and unresolved rows after a head .py read. */
export function recordParsedPython(bucket: HopBucket, path: string, source: string): void {
  const parsed = parsePythonModule(source, path);
  bucket.parsedPythonPaths.add(path);
  for (const u of parsed.unresolved) bucket.unresolvedEdges.push(u);
  for (const e of parsed.edges) bucket.callEdges.push(e);
  refreshHopEligibility(bucket);
}

export function uncoveredHops(input: {
  enumerationIncomplete: boolean;
  hop1Eligible: readonly string[];
  hop2Eligible: readonly string[];
  parsed: ReadonlySet<string>;
  unresolvedHop1?: boolean;
}): Hop[] {
  const out: Hop[] = [];
  const missingHop1 = input.hop1Eligible.some((p) => !input.parsed.has(p));
  const missingHop2 = input.hop2Eligible.some((p) => !input.parsed.has(p));
  if (input.enumerationIncomplete || missingHop1 || input.unresolvedHop1 === true) out.push("hop1");
  if (input.enumerationIncomplete || missingHop2) out.push("hop2");
  return out;
}