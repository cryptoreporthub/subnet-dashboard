/**
 * MC review read dispatch: per-turn bucket, 48-unit read budget, listing stubs (plan §2–§3).
 * Generation lives on the registry entry, not inside the bucket (Ditto D1).
 */

import { randomUUID } from "node:crypto";
import { parseGitHubPrContinuationKey } from "@grok/agent-sdk/channels/github";
import type { Octokit } from "@octokit/rest";
import { reviewTurnKey } from "./gate.js";
import {
  collectCandidatePython,
  createEnumerationState,
  enumerationIncomplete,
  listingPrefixDepth,
  PREFIX_DEPTH_CAP,
  recordListing,
  refreshHopEligibility,
  type EnumerationState,
} from "./call-graph.js";
import { readPr, type PrRef, type PrSnapshot } from "./gh.js";
import type { DiffRead } from "./repo.js";

export const READ_CAP = 48;
export const LISTING_KEY_CAP = 8;

export type DiffPair = {
  headSha: string;
  baseTipSha: string;
  mergeBaseSha: string;
};

export type ReviewScanStats = {
  scannedCount: number;
  eligibleCount: number;
  hop2EligibleCount: number;
  readCap: typeof READ_CAP;
  capped: boolean;
  listedPathCount: number;
  hop2ScannedCount: number;
  uncoveredHops: ("hop1" | "hop2")[];
  unresolvedEdgeCount: number;
  enumerationIncomplete: boolean;
};

export type ReviewScanBucket = {
  diffPair: DiffPair;
  unitsUsed: number;
  listingDeliveryKeys: Set<string>;
  listingFirstResponse: Map<string, { paths: string[]; truncated: boolean }>;
  deliveryCache: Map<string, unknown>;
  diffEvidence: Record<string, unknown>;
  fileEvidence: Record<string, { evidenceSha: string; mergeBaseSha: string; baseTipSha: string }>;
  listedPaths: string[];
  candidatePythonPaths: Set<string>;
  parsedPythonPaths: Set<string>;
  callEdges: unknown[];
  unresolvedEdges: unknown[];
  hop1Eligible: Set<string>;
  hop2Eligible: Set<string>;
  enumeration: EnumerationState;
  stats: ReviewScanStats;
};

type RegistryEntry = { generation: string; bucket: ReviewScanBucket };

const turnRegistry = new Map<string, RegistryEntry>();

export function clearReviewTurnRegistryForTests(): void {
  turnRegistry.clear();
}

function emptyStats(): ReviewScanStats {
  return {
    scannedCount: 0,
    eligibleCount: 0,
    hop2EligibleCount: 0,
    readCap: READ_CAP,
    capped: false,
    listedPathCount: 0,
    hop2ScannedCount: 0,
    uncoveredHops: [],
    unresolvedEdgeCount: 0,
    enumerationIncomplete: false,
  };
}

export function registerReviewTurn(turnKey: string, init: { diffPair: DiffPair }): string {
  const generation = randomUUID();
  const bucket: ReviewScanBucket = {
    diffPair: { ...init.diffPair },
    unitsUsed: 0,
    listingDeliveryKeys: new Set(),
    listingFirstResponse: new Map(),
    deliveryCache: new Map(),
    diffEvidence: {},
    fileEvidence: {},
    listedPaths: [],
    candidatePythonPaths: new Set(),
    parsedPythonPaths: new Set(),
    callEdges: [],
    unresolvedEdges: [],
    hop1Eligible: new Set(),
    hop2Eligible: new Set(),
    enumeration: createEnumerationState(),
    stats: emptyStats(),
  };
  turnRegistry.set(turnKey, { generation, bucket });
  return generation;
}

export function deleteReviewTurnBucket(turnKey: string, generation: string): void {
  const entry = turnRegistry.get(turnKey);
  if (entry !== undefined && entry.generation === generation) {
    turnRegistry.delete(turnKey);
  }
}

export function getBucket(turnKey: string): ReviewScanBucket | undefined {
  return turnRegistry.get(turnKey)?.bucket;
}

export function getRegistryGeneration(turnKey: string): string | undefined {
  return turnRegistry.get(turnKey)?.generation;
}

export type McReviewToolCtx = {
  session: { purpose?: string; continuationKey?: string | null };
  host: { github: { getOctokit: () => Promise<Octokit> } };
};

export async function resolveReviewScan(
  ctx: McReviewToolCtx,
): Promise<
  { ok: true; turnKey: string; bucket: ReviewScanBucket; pr: PrSnapshot; ref: PrRef } | { ok: false; reason: string }
> {
  const ref = parseGitHubPrContinuationKey(ctx.session.continuationKey ?? "");
  if (ref === undefined) {
    return { ok: false, reason: "not-a-pr-session" };
  }
  const octokit = await ctx.host.github.getOctokit();
  const pr = await readPr(octokit, ref);
  const turnKey = reviewTurnKey(ref, pr.headSha);
  const bucket = getBucket(turnKey);
  if (bucket === undefined) {
    return { ok: false, reason: "scan-bucket-missing" };
  }
  refreshCandidatePaths(bucket);
  return { ok: true, turnKey, bucket, pr, ref };
}

function refreshCandidatePaths(bucket: ReviewScanBucket): void {
  bucket.candidatePythonPaths = collectCandidatePython(bucket.enumeration);
  bucket.stats.listedPathCount = bucket.listedPaths.length;
  bucket.stats.enumerationIncomplete = enumerationIncomplete(bucket.enumeration);
  refreshHopEligibility(bucket);
}

export async function withMcReviewRead<T>(
  ctx: McReviewToolCtx,
  run: (bucket: ReviewScanBucket, pr: PrSnapshot, ref: PrRef) => Promise<T>,
): Promise<T | { ok: false; reason: string }> {
  const resolved = await resolveReviewScan(ctx);
  if (!resolved.ok) return resolved;
  return run(resolved.bucket, resolved.pr, resolved.ref);
}

function listingKey(sha: string, prefix: string): string {
  return `${sha}\0${prefix}`;
}

export function diffPairUnbound(bucket: ReviewScanBucket): boolean {
  return bucket.diffPair.baseTipSha === "" || bucket.diffPair.mergeBaseSha === "";
}

export function assertDiffPairFresh(bucket: ReviewScanBucket, pr: PrSnapshot): { ok: true } | { ok: false; reason: "stale-diff-pair" } {
  const tip = pr.baseTipSha ?? "";
  const merge = pr.baseSha ?? "";
  if (pr.headSha !== bucket.diffPair.headSha) {
    return { ok: false, reason: "stale-diff-pair" };
  }
  if (diffPairUnbound(bucket)) {
    return { ok: true };
  }
  if (tip !== bucket.diffPair.baseTipSha || merge !== bucket.diffPair.mergeBaseSha) {
    return { ok: false, reason: "stale-diff-pair" };
  }
  return { ok: true };
}

export function bindDiffPairFromPr(bucket: ReviewScanBucket, pr: PrSnapshot): void {
  bucket.diffPair = {
    headSha: pr.headSha,
    baseTipSha: pr.baseTipSha ?? "",
    mergeBaseSha: pr.baseSha ?? "",
  };
}

export type ListRepoOutcome =
  | { ok: true; paths: string[]; truncated: boolean; alreadyListed?: boolean; priorPathCount?: number }
  | { ok: false; reason: string };

/** §2 listing delivery: 0 units, repeat stub, 8 distinct keys. */
export function deliverListing(
  bucket: ReviewScanBucket,
  sha: string,
  prefix: string,
  fresh: { paths: string[]; truncated: boolean },
): ListRepoOutcome {
  if (listingPrefixDepth(prefix) > PREFIX_DEPTH_CAP) {
    bucket.enumeration.listingKeysExhausted = true;
    refreshCandidatePaths(bucket);
    return { ok: false, reason: "listing-budget-exhausted" };
  }
  const key = listingKey(sha, prefix);
  if (bucket.listingDeliveryKeys.has(key)) {
    const first = bucket.listingFirstResponse.get(key);
    return {
      ok: true,
      paths: [],
      truncated: first?.truncated ?? false,
      alreadyListed: true,
      priorPathCount: first?.paths.length ?? 0,
    };
  }
  if (bucket.listingDeliveryKeys.size >= LISTING_KEY_CAP) {
    bucket.enumeration.listingKeysExhausted = true;
    refreshCandidatePaths(bucket);
    return { ok: false, reason: "listing-budget-exhausted" };
  }
  bucket.listingDeliveryKeys.add(key);
  bucket.listingFirstResponse.set(key, { paths: [...fresh.paths], truncated: fresh.truncated });
  recordListing(bucket.enumeration, { prefix, paths: fresh.paths, truncated: fresh.truncated });
  for (const p of fresh.paths) {
    if (!bucket.listedPaths.includes(p)) bucket.listedPaths.push(p);
  }
  refreshCandidatePaths(bucket);
  return { ok: true, paths: fresh.paths, truncated: fresh.truncated };
}

/** §2 diff charge: reserve-only; strip uncharged patch bodies from tool return. */
export function chargeAndStripDiff(bucket: ReviewScanBucket, pr: PrSnapshot, diff: Extract<DiffRead, { ok: true }>): {
  files: typeof diff.files;
  charged: number;
  capped: boolean;
} {
  const pairCheck = assertDiffPairFresh(bucket, pr);
  if (!pairCheck.ok) {
    throw new Error("stale-diff-pair");
  }
  if (diffPairUnbound(bucket)) {
    bindDiffPairFromPr(bucket, pr);
  }
  const reserve = READ_CAP - bucket.unitsUsed;
  if (reserve <= 0) throw new Error("read-budget-exhausted");
  const patchFiles = diff.files.filter((f) => f.patch !== undefined && f.patchOmitted === undefined);
  const actual = patchFiles.length;
  const charged = Math.min(actual, reserve);
  bucket.unitsUsed += charged;
  bucket.stats.capped = bucket.stats.capped || actual > charged;
  let patchSeen = 0;
  const out = diff.files.map((file) => {
    const hasPatch = file.patch !== undefined && file.patchOmitted === undefined;
    if (!hasPatch) return file;
    if (patchSeen < charged) {
      patchSeen += 1;
      bucket.diffEvidence[file.path] = {
        evidenceSha: pr.headSha,
        mergeBaseSha: bucket.diffPair.mergeBaseSha,
        baseTipSha: bucket.diffPair.baseTipSha,
      };
      bucket.stats.scannedCount += 1;
      return file;
    }
    const { patch: _patch, ...rest } = file;
    return { ...rest, patchOmitted: "read-budget: not charged this turn" };
  });
  return { files: out, charged, capped: actual > charged };
}

export function readFileCacheKey(input: {
  path: string;
  at: string;
  sha: string;
  startLine: number;
  endLine: number;
}): string {
  return `${input.path}\0${input.at}\0${input.sha}\0${input.startLine}-${input.endLine}`;
}

export function chargeReadFile(
  bucket: ReviewScanBucket,
  pr: PrSnapshot,
  cacheKey: string,
  first: boolean,
  capture?: { path: string; at: string; evidenceSha: string },
): { charge: number } | { ok: false; reason: "read-budget-exhausted" } {
  if (!first) return { charge: 0 };
  if (bucket.unitsUsed >= READ_CAP) return { ok: false, reason: "read-budget-exhausted" };
  bucket.unitsUsed += 1;
  bucket.stats.scannedCount += 1;
  if (capture !== undefined && capture.at === "head") {
    bucket.fileEvidence[capture.path] = {
      evidenceSha: capture.evidenceSha,
      mergeBaseSha: bucket.diffPair.mergeBaseSha,
      baseTipSha: bucket.diffPair.baseTipSha,
    };
  }
  return { charge: 1 };
}