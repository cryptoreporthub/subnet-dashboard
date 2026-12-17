/**
 * MC post_verdict warning validation and scan footer (plan §2 footer, §4).
 */

import type { ReviewScanBucket } from "./mc-review-dispatch.js";
import { uncoveredHops as computeUncoveredHops } from "./call-graph.js";

export type McWarning = {
  hop: 0 | 1 | 2;
  severity: string;
  path: string;
  line?: number;
  token?: string;
  chain?: string[];
  measured?: string;
};

export function renderScanFooter(bucket: ReviewScanBucket): string {
  const s = bucket.stats;
  const hops = computeUncoveredHops({
    enumerationIncomplete: s.enumerationIncomplete,
    hop1Eligible: [...bucket.hop1Eligible],
    hop2Eligible: [...bucket.hop2Eligible],
    parsed: bucket.parsedPythonPaths,
    unresolvedHop1: bucket.unresolvedEdges.length > 0,
  });
  s.uncoveredHops = hops;
  let line = `Scan: read ${s.scannedCount} of ${s.eligibleCount} eligible files (hop-2 paths scanned: ${s.hop2ScannedCount} of ${s.hop2EligibleCount})`;
  if (s.capped) line += `, capped at ${s.readCap} content units`;
  if (s.unresolvedEdgeCount > 0) line += `; unresolved edges: ${s.unresolvedEdgeCount}`;
  if (hops.length > 0) line += `; uncovered hops: ${hops.join(", ")}`;
  if (s.enumerationIncomplete) line += "; enumeration incomplete";
  return line;
}

/** Drop warnings that lack server-held evidence at head (+ base pair for diff-sourced). */
export function filterWarningsForBucket(bucket: ReviewScanBucket, headSha: string, warnings: McWarning[]): McWarning[] {
  const kept: McWarning[] = [];
  for (const w of warnings) {
    if (w.hop === 0) {
      if (bucket.diffEvidence[w.path] !== undefined || bucket.fileEvidence[w.path] !== undefined) {
        kept.push(w);
      }
      continue;
    }
    const fe = bucket.fileEvidence[w.path];
    if (fe !== undefined && fe.evidenceSha === headSha) {
      kept.push(w);
    }
  }
  return kept;
}