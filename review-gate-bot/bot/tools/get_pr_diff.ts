import { defineTool } from "@grok/agent-sdk/tools";
import { parseGitHubPrContinuationKey } from "@grok/agent-sdk/channels/github";
import { z } from "zod";
import { readPr } from "../lib/gh.js";
import { readDiffFixture, readPrFixture } from "../lib/fixtures.js";
import { readDiff } from "../lib/repo.js";
import { READ_CAP, assertDiffPairFresh, chargeAndStripDiff, withMcReviewRead } from "../lib/mc-review-dispatch.js";

/**
 * The change itself: each file's patch, for the head the review is about.
 *
 * Read-only. The PR comes from the session, the head is checked against the live
 * PR, and patches are scrubbed of secret-shaped values and capped in size.
 */
export default defineTool({
  description:
    "Read this PR's diff: path, status, counts and patch per changed file. Pass the head SHA from check_gate_state; refused if the head has moved. Name paths to read only some files. A cut or missing patch is flagged; read the file at head instead. A diff of 300 or more files is refused: read the files you need at head.",
  inputSchema: z.object({
    headSha: z.string().regex(/^[0-9a-f]{40}$/, "a full 40-character head SHA"),
    paths: z
      .array(z.string().min(1).max(300))
      .max(50)
      .optional()
      .describe(
        "Only these changed files. Call once without paths first for the authoritative SHA-pinned full diff before narrowing.",
      ),
  }),
  effect: "read",
  async execute(input, ctx) {
    if (ctx.session.purpose === "eval") {
      const [pr, diff] = await Promise.all([readPrFixture(ctx.workspaceDir), readDiffFixture(ctx.workspaceDir)]);
      if (pr !== undefined && pr.headSha !== input.headSha) {
        return { ok: false, reason: "stale-head", current: pr.headSha };
      }
      if (diff === undefined) {
        return { ok: false, reason: "no diff in this fixture" };
      }
      const wanted = input.paths === undefined ? undefined : new Set(input.paths);
      const files = wanted === undefined ? diff.files : diff.files.filter((file) => wanted.has(file.path));
      return { ok: true, ...diff, files, source: "fixture" };
    }

    const ref = parseGitHubPrContinuationKey(ctx.session.continuationKey ?? "");
    if (ref === undefined) {
      throw new Error("get_pr_diff needs a GitHub pull request session");
    }
    const octokit = await ctx.host.github.getOctokit();
    const wrapped = await withMcReviewRead(ctx, async (bucket, pr, refInner) => {
      if (pr.headSha !== input.headSha) {
        return { ok: false as const, reason: "stale-head" as const, current: pr.headSha };
      }
      if (pr.baseSha === undefined || pr.baseSha === "") {
        return { ok: false as const, reason: "base not available" as const };
      }
      const freshPair = assertDiffPairFresh(bucket, pr);
      if (!freshPair.ok) {
        return { ok: false as const, reason: "stale-diff-pair" as const };
      }
      if (bucket.unitsUsed >= READ_CAP) {
        return { ok: false as const, reason: "read-budget-exhausted" as const };
      }
      const reserve = READ_CAP - bucket.unitsUsed;
      if (reserve === 0) {
        return { ok: false as const, reason: "read-budget-exhausted" as const };
      }
      const diff = await readDiff(octokit, refInner, { head: pr.headSha, base: pr.baseSha, paths: input.paths });
      if (!diff.ok) return diff;
      const stripped = chargeAndStripDiff(bucket, pr, diff);
      return {
        ok: true as const,
        head: pr.headSha,
        base: pr.baseSha,
        files: stripped.files,
        source: "github" as const,
      };
    });
    if (typeof wrapped === "object" && wrapped !== null && "reason" in wrapped && wrapped.ok === false) {
      if (wrapped.reason === "stale-head" && "current" in wrapped) return wrapped;
      return wrapped;
    }
    return wrapped;
  },
});
