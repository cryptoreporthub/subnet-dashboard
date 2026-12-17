import { defineTool } from "@grok/agent-sdk/tools";
import { parseGitHubPrContinuationKey } from "@grok/agent-sdk/channels/github";
import { z } from "zod";
import { readPr } from "../lib/gh.js";
import { readPrFixture, readRepoFixture } from "../lib/fixtures.js";
import { capListing, listRepoFiles } from "../lib/repo.js";
import { deliverListing, withMcReviewRead } from "../lib/mc-review-dispatch.js";

/**
 * Which files exist, at the PR's head or its base. Lets the reviewer find the
 * consumers of a value the diff changes, and see what a change deleted.
 */
export default defineTool({
  description:
    "List repository files at this PR's head or base commit, optionally under a path prefix such as `internal/council/`. The commit is the PR's own, never a ref you choose. A cut listing is flagged; narrow the prefix.",
  inputSchema: z.object({
    at: z
      .enum(["head", "base"])
      .optional()
      .default("head")
      .describe("`head` is the code under review; `base` is what it replaces. Defaults to head when omitted."),
    prefix: z.string().max(300).optional(),
  }),
  effect: "read",
  async execute(input, ctx) {
    const at = input.at ?? "head";
    if (ctx.session.purpose === "eval") {
      const [pr, repo] = await Promise.all([readPrFixture(ctx.workspaceDir), readRepoFixture(ctx.workspaceDir)]);
      if (pr === undefined || repo === undefined) {
        return { ok: false, reason: "no repository in this fixture" };
      }
      const prefix = input.prefix ?? "";
      const capped = capListing(Object.keys(repo.files).filter((path) => path.startsWith(prefix)));
      return { ok: true, sha: at === "head" ? pr.headSha : pr.baseSha, ...capped, source: "fixture" };
    }

    const ref = parseGitHubPrContinuationKey(ctx.session.continuationKey ?? "");
    if (ref === undefined) {
      throw new Error("list_repo_files needs a GitHub pull request session");
    }
    const octokit = await ctx.host.github.getOctokit();
    if (at === "base") {
      const pr = await readPr(octokit, ref);
      if (pr.baseSha === undefined || pr.baseSha === "") {
        return { ok: false, reason: "base not available" };
      }
      return { ok: true, ...(await listRepoFiles(octokit, ref, pr.baseSha, { prefix: input.prefix })), source: "github" };
    }
    const wrapped = await withMcReviewRead(ctx, async (bucket, pr, refInner) => {
      const prefix = input.prefix ?? "";
      const listed = await listRepoFiles(octokit, refInner, pr.headSha, { prefix: input.prefix });
      const delivered = deliverListing(bucket, pr.headSha, prefix, {
        paths: listed.paths,
        truncated: listed.truncated,
      });
      if (!delivered.ok) return delivered;
      return {
        ok: true as const,
        sha: pr.headSha,
        paths: delivered.paths,
        truncated: delivered.truncated,
        alreadyListed: delivered.alreadyListed,
        priorPathCount: delivered.priorPathCount,
        source: "github" as const,
      };
    });
    if (typeof wrapped === "object" && wrapped !== null && "ok" in wrapped && wrapped.ok === false && "reason" in wrapped) {
      return wrapped;
    }
    return wrapped;
  },
});
