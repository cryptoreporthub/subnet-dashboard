import assert from "node:assert/strict";
import test from "node:test";
import type { Octokit } from "@octokit/rest";
import {
  bindDiffPairFromPr,
  clearReviewTurnRegistryForTests,
  getBucket,
  registerReviewTurn,
} from "../bot/lib/mc-review-dispatch.js";
import { reviewTurnKey } from "../bot/lib/gate.js";
import { readPr } from "../bot/lib/gh.js";
import getPrDiff from "../bot/tools/get_pr_diff.js";

const HEAD = "a".repeat(40);
const BASE = "b".repeat(40);
const TIP = "d".repeat(40);
const KEY = "cont:github-pr:cryptoreporthub/subnet-dashboard#1522";
const REF = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
const TURN = reviewTurnKey(REF, HEAD);
type Execute = (input: unknown, ctx: unknown) => Promise<unknown>;
const run = (tool: unknown): Execute => (tool as { execute: Execute }).execute;

function octokit(baseTip: string): Octokit {
  return {
    paginate: async () => [],
    rest: {
      pulls: {
        get: async () => ({
          data: {
            number: 1522,
            head: { sha: HEAD },
            base: { sha: BASE, ref: "main", repo: { owner: { login: REF.owner }, name: REF.repo } },
            draft: false,
          },
        }),
      },
      repos: {
        compareCommitsWithBasehead: async () => ({
          data: { files: [{ filename: "a.py", status: "modified", patch: "+x=1\n" }], merge_base_commit: { sha: BASE } },
        }),
        getBranch: async () => ({ data: { commit: { sha: baseTip } } }),
      },
    },
  } as unknown as Octokit;
}

test("first get_pr_diff binds empty diffPair instead of stale-diff-pair", async () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: "", mergeBaseSha: "" } });
  const o = octokit(TIP);
  const out = (await run(getPrDiff)({ headSha: HEAD }, { session: { purpose: "prod", continuationKey: KEY }, host: { github: { getOctokit: async () => o } } })) as Record<string, unknown>;
  assert.equal(out.ok, true);
  const bucket = getBucket(TURN)!;
  assert.equal(bucket.diffPair.baseTipSha, TIP);
  assert.equal(bucket.diffPair.mergeBaseSha, BASE);
});

test("registerReviewTurn baseTipSha matches readPr for the same snapshot", async () => {
  clearReviewTurnRegistryForTests();
  const o = octokit(TIP);
  const pr = await readPr(o, REF);
  registerReviewTurn(TURN, {
    diffPair: { headSha: pr.headSha, baseTipSha: pr.baseTipSha ?? "", mergeBaseSha: pr.baseSha ?? "" },
  });
  assert.equal(getBucket(TURN)?.diffPair.baseTipSha, TIP);
});

test("bound diffPair refuses baseTipSha drift on later fetch", async () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: TIP, mergeBaseSha: BASE } });
  const otherTip = "e".repeat(40);
  const out = (await run(getPrDiff)({ headSha: HEAD }, { session: { purpose: "prod", continuationKey: KEY }, host: { github: { getOctokit: async () => octokit(otherTip) } } })) as Record<string, unknown>;
  assert.equal(out.ok, false);
  assert.equal(out.reason, "stale-diff-pair");
});

test("bindDiffPairFromPr overwrites empty bases only on first fetch path", () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: "", mergeBaseSha: "" } });
  const bucket = getBucket(TURN)!;
  bindDiffPairFromPr(bucket, { headSha: HEAD, baseSha: BASE, baseTipSha: TIP } as Awaited<ReturnType<typeof readPr>>);
  assert.equal(bucket.diffPair.baseTipSha, TIP);
});