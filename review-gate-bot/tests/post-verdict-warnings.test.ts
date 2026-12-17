/**
 * LIMIT: `T-post-verdict-divergent-race` asserts a single PR comment from two concurrent
 * `postVerdictComment` calls but does not prove those calls overlapped on the mutex and
 * does not test plan §5 latest-marker-body when two verdict bodies race.
 */
import assert from "node:assert/strict";
import test from "node:test";
import type { Octokit } from "@octokit/rest";
import type { HostKvApi } from "@grok/agent-sdk/kv";
import { clearReviewTurnRegistryForTests, registerReviewTurn } from "../bot/lib/mc-review-dispatch.js";
import { reviewTurnKey } from "../bot/lib/gate.js";
import { postVerdictComment } from "../bot/lib/tag.js";
import { marker } from "../bot/lib/verdicts.js";
import postVerdict, { composeVerdictBody } from "../bot/tools/post_verdict.js";

const HEAD = "a".repeat(40);
const BASE = "b".repeat(40);
const TIP2 = "c".repeat(40);
const KEY = "cont:github-pr:cryptoreporthub/subnet-dashboard#1522";
const REF = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
const TURN = reviewTurnKey(REF, HEAD);
type Execute = (input: unknown, ctx: unknown) => Promise<unknown>;
const run = (tool: unknown): Execute => (tool as { execute: Execute }).execute;

const skills = [
  { skill: "adversarial-review", used: true, note: "n" },
  { skill: "owner-rules", used: true, note: "n" },
  { skill: "settled-check", used: true, note: "n" },
];

function kv(): HostKvApi {
  const store = new Map<string, unknown>();
  return {
    async get(key) {
      return store.get(key) as never;
    },
    async put(key, value) {
      store.set(key, value);
    },
    async delete(key) {
      store.delete(key);
    },
  };
}

function octokit(baseTip: string, comments: { id: number; body: string; created_at: string; user: { login: string; type: string }; performed_via_github_app: null }[] = []): Octokit {
  const listComments = () => {};
  return {
    paginate: async (fn: unknown) => (fn === listComments ? comments : []),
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
        compareCommitsWithBasehead: async () => ({ data: { files: [], merge_base_commit: { sha: BASE } } }),
        getBranch: async () => ({ data: { commit: { sha: baseTip } } }),
      },
      issues: {
        listComments,
        createComment: async ({ body }: { body: string }) => ({ data: { id: 1, body } }),
      },
    },
  } as unknown as Octokit;
}

test("T-post-verdict-warnings-schema: compose includes scan footer", () => {
  const body = composeVerdictBody({
    verdict: "PASS",
    headSha: HEAD,
    body: "ok",
    skills,
    scanFooter: "Scan: read 1 of 2 eligible files",
  });
  assert.match(body, /Scan: read 1 of 2/);
});

test("T-post-verdict-stale-base-tip: only baseTipSha drift refuses post", async () => {
  clearReviewTurnRegistryForTests();
  registerReviewTurn(TURN, { diffPair: { headSha: HEAD, baseTipSha: BASE, mergeBaseSha: BASE } });
  const result = (await run(postVerdict)(
    {
      headSha: HEAD,
      verdict: "PASS",
      body: "ok",
      blocking: [],
      skills,
      warnings: [],
    },
    { session: { purpose: "prod", continuationKey: KEY }, host: { github: { getOctokit: async () => octokit(TIP2) }, kv: kv() } },
  )) as Record<string, unknown>;
  assert.equal(result.posted, false);
  assert.equal(result.reason, "stale-diff-pair");
});

test("T-post-verdict-sequential-dedupe: second post is already-posted", async () => {
  const comments: { id: number; body: string; created_at: string; user: { login: string; type: string }; performed_via_github_app: null }[] = [];
  const octo = octokit(BASE, comments);
  octo.rest.issues.createComment = (async ({ body }: { body: string }) => {
    const row = { id: comments.length + 1, body, created_at: new Date().toISOString(), user: { login: "simi-revision[bot]", type: "Bot" }, performed_via_github_app: null };
    comments.push(row);
    return { data: { id: row.id } };
  }) as never;
  const store = kv();
  const body = composeVerdictBody({ verdict: "PASS", headSha: HEAD, body: "ok", skills });
  const first = await postVerdictComment({ octokit: octo, kv: store, ref: REF, headSha: HEAD, currentHeadSha: HEAD, body });
  const second = await postVerdictComment({ octokit: octo, kv: store, ref: REF, headSha: HEAD, currentHeadSha: HEAD, body });
  assert.equal(first.reason, "posted");
  assert.equal(second.reason, "already-posted");
});

test("T-post-verdict-divergent-race: parallel postVerdictComment leaves one PR comment", async () => {
  const comments: { id: number; body: string; created_at: string; user: { login: string; type: string }; performed_via_github_app: null }[] = [];
  const octo = octokit(BASE, comments);
  octo.rest.issues.createComment = (async ({ body }: { body: string }) => {
    const row = { id: comments.length + 1, body, created_at: new Date().toISOString(), user: { login: "simi-revision[bot]", type: "Bot" }, performed_via_github_app: null };
    comments.push(row);
    return { data: { id: row.id } };
  }) as never;
  const store = kv();
  const body = composeVerdictBody({ verdict: "PASS", headSha: HEAD, body: "race", skills });
  const [first, second] = await Promise.all([
    postVerdictComment({ octokit: octo, kv: store, ref: REF, headSha: HEAD, currentHeadSha: HEAD, body }),
    postVerdictComment({ octokit: octo, kv: store, ref: REF, headSha: HEAD, currentHeadSha: HEAD, body }),
  ]);
  assert.equal(comments.length, 1);
  const reasons = new Set([first.reason, second.reason]);
  assert.ok(reasons.has("posted"));
  assert.ok(reasons.has("already-posted"));
});