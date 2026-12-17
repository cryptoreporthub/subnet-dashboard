import assert from "node:assert/strict";
import test from "node:test";
import type { Octokit } from "@octokit/rest";
import {
  READ_CAP,
  clearReviewTurnRegistryForTests,
  deliverListing,
  getBucket,
  registerReviewTurn,
} from "../bot/lib/mc-review-dispatch.js";
import { createEnumerationState, enumerationIncomplete, recordListing } from "../bot/lib/call-graph.js";
import { reviewTurnKey } from "../bot/lib/gate.js";
import listRepoFilesTool from "../bot/tools/list_repo_files.js";
import readRepoFileTool from "../bot/tools/read_repo_file.js";
import getPrDiffTool from "../bot/tools/get_pr_diff.js";

const HEAD = "a".repeat(40);
const BASE = "b".repeat(40);
const KEY = "cont:github-pr:cryptoreporthub/subnet-dashboard#1522";
const REF = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
const TURN = reviewTurnKey(REF, HEAD);
type Execute = (input: unknown, ctx: unknown) => Promise<unknown>;
const run = (tool: unknown): Execute => (tool as { execute: Execute }).execute;

function octokit(patches: number): Octokit {
  const files = Array.from({ length: patches }, (_, i) => ({
    filename: `f${i}.py`,
    status: "modified",
    patch: `+line${i}\n`,
  }));
  return {
    paginate: async () => [],
    rest: {
      pulls: {
        get: async () => ({
          data: { number: 1522, head: { sha: HEAD }, base: { sha: BASE, ref: "main", repo: { owner: { login: REF.owner }, name: REF.repo } }, draft: false },
        }),
      },
      repos: {
        compareCommitsWithBasehead: async () => ({ data: { files, merge_base_commit: { sha: BASE } } }),
        getContent: async ({ path }: { path: string }) => ({
          data: { type: "file", content: Buffer.from(`# ${path}\n`).toString("base64"), encoding: "base64" },
        }),
        getBranch: async () => ({ data: { commit: { sha: BASE } } }),
        getTree: async () => ({ data: { tree: [], truncated: false } }),
      },
    },
  } as unknown as Octokit;
}

function ctx(o: Octokit) {
  return { session: { purpose: "prod", continuationKey: KEY }, host: { github: { getOctokit: async () => o } } };
}

test("T-mc-scan-budget: repeat read_repo_file is stubbed and free", async () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE } });
  const o = octokit(0);
  const first = (await run(readRepoFileTool)({ path: "a.py" }, ctx(o))) as Record<string, unknown>;
  const second = (await run(readRepoFileTool)({ path: "a.py" }, ctx(o))) as Record<string, unknown>;
  assert.equal(first.alreadyRead, undefined);
  assert.equal(second.alreadyRead, true);
  assert.equal(second.text, "");
  assert.equal(getBucket(TURN)?.unitsUsed, 1);
});

test("T-mc-scan-budget: diff strips uncharged patches at cap", async () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE } });
  getBucket(TURN)!.unitsUsed = READ_CAP - 2;
  const o = octokit(5);
  const out = (await run(getPrDiffTool)({ headSha: HEAD }, ctx(o))) as { ok: boolean; files: { patch?: string; patchOmitted?: string }[] };
  assert.equal(out.ok, true);
  const withPatch = out.files.filter((f) => f.patch !== undefined);
  assert.equal(withPatch.length, 2);
  assert.ok(out.files.some((f) => f.patchOmitted !== undefined));
  assert.equal(getBucket(TURN)?.unitsUsed, READ_CAP);
});

test("T-mc-scan-budget: listing repeat echoes truncated and stays incomplete", () => {
  clearReviewTurnRegistryForTests();
  const gen = registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE } });
  const bucket = getBucket(TURN)!;
  deliverListing(bucket, HEAD, "", { paths: ["a.py"], truncated: true });
  const repeat = deliverListing(bucket, HEAD, "", { paths: [], truncated: false });
  assert.equal(repeat.ok, true);
  if (repeat.ok) {
    assert.equal(repeat.truncated, true);
    assert.equal(repeat.alreadyListed, true);
  }
  const state = createEnumerationState();
  recordListing(state, { prefix: "", paths: ["a.py"], truncated: true });
  assert.equal(enumerationIncomplete(state), true);
  void gen;
});

test("T-mc-scan-budget: eighth distinct listing key then listing-budget-exhausted", () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE } });
  const bucket = getBucket(TURN)!;
  for (let i = 0; i < 8; i += 1) {
    const r = deliverListing(bucket, HEAD, `p${i}/`, { paths: [`p${i}/x.py`], truncated: false });
    assert.equal(r.ok, true);
  }
  const refused = deliverListing(bucket, HEAD, "p9/", { paths: ["p9/x.py"], truncated: false });
  assert.equal(refused.ok, false);
  if (!refused.ok) assert.equal(refused.reason, "listing-budget-exhausted");
});