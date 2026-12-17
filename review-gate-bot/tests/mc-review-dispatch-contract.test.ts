/**
 * LIMIT: subtest C not implemented — Replit #4 (SDK channel→tools proof) is follow-up, not closed by this PR.
 */
import assert from "node:assert/strict";
import test from "node:test";
import type { Octokit } from "@octokit/rest";
import {
  clearReviewTurnRegistryForTests,
  deleteReviewTurnBucket,
  getBucket,
  getRegistryGeneration,
  registerReviewTurn,
} from "../bot/lib/mc-review-dispatch.js";
import { reviewTurnKey } from "../bot/lib/gate.js";
import getPrDiff from "../bot/tools/get_pr_diff.js";
import readRepoFile from "../bot/tools/read_repo_file.js";

const HEAD = "a".repeat(40);
const BASE = "b".repeat(40);
const KEY = "cont:github-pr:cryptoreporthub/subnet-dashboard#1522";
const REF = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
const TURN = reviewTurnKey(REF, HEAD);
type Execute = (input: unknown, ctx: unknown) => Promise<unknown>;
const run = (tool: unknown): Execute => (tool as { execute: Execute }).execute;

function octokit(): Octokit {
  const files = [{ filename: "a.py", status: "modified", patch: "+x=1\n" }];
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
        getContent: async () => ({ data: { type: "file", content: Buffer.from("print(1)\n").toString("base64"), encoding: "base64" } }),
        getBranch: async () => ({ data: { commit: { sha: BASE } } }),
      },
    },
  } as unknown as Octokit;
}

function ctx(octokitInst: Octokit) {
  return {
    session: { purpose: "prod", continuationKey: KEY },
    host: { github: { getOctokit: async () => octokitInst } },
  };
}

test("T-mc-review-dispatch-contract A: register then tools share one bucket", async () => {
  clearReviewTurnRegistryForTests();
  const gen = registerReviewTurn(TURN, {
    diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE },
  });
  const ok = getBucket(TURN);
  assert.ok(ok);
  await run(getPrDiff)({ headSha: HEAD }, ctx(octokit()));
  assert.equal(getBucket(TURN)?.unitsUsed, 1);
  await run(readRepoFile)({ path: "a.py" }, ctx(octokit()));
  assert.equal(getBucket(TURN)?.unitsUsed, 2);
  deleteReviewTurnBucket(TURN, gen);
  assert.equal(getBucket(TURN), undefined);
});

test("T-mc-review-bucket-generation: gen1 delete leaves gen2 live", () => {
  clearReviewTurnRegistryForTests();
  const gen1 = registerReviewTurn(TURN, {
    diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE },
  });
  const gen2 = registerReviewTurn(TURN, {
    diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE },
  });
  assert.notEqual(gen1, getRegistryGeneration(TURN));
  deleteReviewTurnBucket(TURN, gen1);
  assert.equal(getRegistryGeneration(TURN), gen2);
  assert.ok(getBucket(TURN));
  deleteReviewTurnBucket(TURN, gen2);
  assert.equal(getBucket(TURN), undefined);
});