import assert from "node:assert/strict";
import test from "node:test";
import {
  childPrefixesFromPaths,
  collectCandidatePython,
  createEnumerationState,
  enumerationIncomplete,
  parsePythonModule,
  recordListing,
  recordParsedPython,
  refreshHopEligibility,
  uncoveredHops,
} from "../bot/lib/call-graph.js";
import { clearReviewTurnRegistryForTests, getBucket, registerReviewTurn } from "../bot/lib/mc-review-dispatch.js";
import { reviewTurnKey } from "../bot/lib/gate.js";
import { renderScanFooter } from "../bot/lib/mc-post-verdict.js";

const CALL_GRAPH_HEAD = "f".repeat(40);
const CALL_GRAPH_REF = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
const CALL_GRAPH_TURN = reviewTurnKey(CALL_GRAPH_REF, CALL_GRAPH_HEAD);

function hopBucket() {
  return {
    diffEvidence: { "pkg/leaf.py": {} },
    callEdges: [] as unknown[],
    unresolvedEdges: [] as unknown[],
    parsedPythonPaths: new Set<string>(),
    candidatePythonPaths: new Set<string>(),
    hop1Eligible: new Set<string>(),
    hop2Eligible: new Set<string>(),
    stats: { eligibleCount: 0, hop2EligibleCount: 0, hop2ScannedCount: 0, unresolvedEdgeCount: 0 },
  };
}

test("T-call-graph-hidden-dir: truncated root with complete a/b children stays enumerationIncomplete", () => {
  const state = createEnumerationState();
  const pathsA = Array.from({ length: 100 }, (_, i) => `a/f${i}.py`);
  const pathsB = Array.from({ length: 50 }, (_, i) => `b/f${i}.py`);
  recordListing(state, { prefix: "", paths: [...pathsA, ...pathsB], truncated: true });
  recordListing(state, { prefix: "a/", paths: pathsA, truncated: false });
  recordListing(state, { prefix: "b/", paths: pathsB, truncated: false });
  assert.equal(enumerationIncomplete(state), true);
  const hops = uncoveredHops({
    enumerationIncomplete: enumerationIncomplete(state),
    hop1Eligible: ["z/caller.py"],
    hop2Eligible: ["z/other.py"],
    parsed: new Set(),
  });
  assert.ok(hops.includes("hop1"));
  assert.ok(hops.includes("hop2"));
});

test("T-call-graph-hidden-dir: resolved children do not clear truncated root", () => {
  const state = createEnumerationState();
  recordListing(state, { prefix: "", paths: ["a/x.py"], truncated: true });
  recordListing(state, { prefix: "a/", paths: ["a/x.py"], truncated: false });
  assert.equal(enumerationIncomplete(state), true);
});

test("T-call-graph-candidate-scan: unread candidate .py yields hop1 uncovered when enumeration complete", () => {
  const state = createEnumerationState();
  recordListing(state, { prefix: "", paths: ["pkg/a.py", "pkg/b.py"], truncated: false });
  const candidates = collectCandidatePython(state);
  assert.ok(candidates.has("pkg/b.py"));
  const hops = uncoveredHops({
    enumerationIncomplete: false,
    hop1Eligible: ["pkg/b.py"],
    hop2Eligible: [],
    parsed: new Set(["pkg/a.py"]),
  });
  assert.deepEqual(hops, ["hop1"]);
});

test("T-call-graph-alias-unresolved: getattr call is unresolved", () => {
  const source = "def f():\n  getattr(x, 'y')\n";
  const parsed = parsePythonModule(source, "mod.py");
  assert.ok(parsed.unresolved.some((e) => e.reason === "dynamic-call"));
});

test("childPrefixesFromPaths derives next directory segments", () => {
  const kids = childPrefixesFromPaths(["a/b/c.py", "a/d/e.py"], "");
  assert.deepEqual(kids, ["a/"]);
});

test("two-hop covered chain is not reported uncovered when enumeration complete", () => {
  const state = createEnumerationState();
  recordListing(state, { prefix: "", paths: ["pkg/leaf.py", "pkg/caller.py", "pkg/outer.py"], truncated: false });
  const bucket = hopBucket();
  bucket.candidatePythonPaths = collectCandidatePython(state);
  recordParsedPython(bucket, "pkg/leaf.py", "def f():\n  return 1\n");
  recordParsedPython(bucket, "pkg/caller.py", "from pkg.leaf import f\n");
  recordParsedPython(bucket, "pkg/outer.py", "from pkg.caller import g\n");
  const hops = uncoveredHops({
    enumerationIncomplete: false,
    hop1Eligible: [...bucket.hop1Eligible],
    hop2Eligible: [...bucket.hop2Eligible],
    parsed: bucket.parsedPythonPaths,
    unresolvedHop1: false,
  });
  assert.deepEqual(hops, []);
});

test("unread caller of changed leaf is hop1 uncovered in renderScanFooter", () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(CALL_GRAPH_TURN, {
    diffPair: { headSha: CALL_GRAPH_HEAD, baseTipSha: "b".repeat(40), mergeBaseSha: "c".repeat(40) },
  });
  const bucket = getBucket(CALL_GRAPH_TURN)!;
  bucket.diffEvidence["pkg/leaf.py"] = {};
  bucket.stats.enumerationIncomplete = false;
  recordParsedPython(bucket, "pkg/caller.py", "from pkg.leaf import f\n");
  bucket.parsedPythonPaths.delete("pkg/caller.py");
  refreshHopEligibility(bucket);
  assert.ok(bucket.hop1Eligible.has("pkg/caller.py"));
  const footer = renderScanFooter(bucket);
  assert.match(footer, /uncovered hops:.*hop1/);
});

test("truncated unresolved callee chain marks hop1 uncovered", () => {
  const bucket = hopBucket();
  recordParsedPython(bucket, "pkg/mid.py", "def f():\n  getattr(x, 'y')\n");
  const hops = uncoveredHops({
    enumerationIncomplete: false,
    hop1Eligible: [...bucket.hop1Eligible],
    hop2Eligible: [...bucket.hop2Eligible],
    parsed: bucket.parsedPythonPaths,
    unresolvedHop1: bucket.unresolvedEdges.length > 0,
  });
  assert.ok(hops.includes("hop1"));
});