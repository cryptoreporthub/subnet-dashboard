import { defineTool } from "@grok/agent-sdk/tools";
import { parseGitHubPrContinuationKey } from "@grok/agent-sdk/channels/github";
import { z } from "zod";
import { PrHeadMovedDuringReadError, readPr, staleHeadCurrentFromReadError } from "../lib/gh.js";
import { redactSecrets } from "../lib/redact.js";
import { postVerdictComment } from "../lib/tag.js";
import { assertDiffPairFresh, resolveReviewScan } from "../lib/mc-review-dispatch.js";
import { filterWarningsForBucket, renderScanFooter, type McWarning } from "../lib/mc-post-verdict.js";

const Sha = z.string().regex(/^[0-9a-f]{40}$/, "a full 40-character head SHA");

/**
 * Findings that rule out a PASS whatever severity the review gave them. The
 * model declares them; the tool enforces the consequence, because a verdict is
 * a side effect and the code owns side-effect gates.
 */
const BLOCKING_KINDS = ["never-expires", "overflow", "aborts-cycle", "poisons-later-row"] as const;

const REQUIRED_SKILLS = ["adversarial-review", "owner-rules", "settled-check"] as const;

const SkillsTable = z
  .array(
    z.object({
      skill: z.string().min(1),
      used: z.boolean(),
      note: z.string().min(1).describe("What it found or changed, or `skipped: <reason>`."),
    }),
  )
  .min(1)
  .superRefine((rows, ctx) => {
    const seen = new Map<string, number>();
    for (const row of rows) {
      seen.set(row.skill, (seen.get(row.skill) ?? 0) + 1);
    }
    for (const skill of REQUIRED_SKILLS) {
      const count = seen.get(skill) ?? 0;
      if (count !== 1) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: `the Skills table must include exactly one row for \`${skill}\``,
        });
      }
    }
  });

function renderTable(skills: { skill: string; used: boolean; note: string }[]): string {
  const rows = skills.map((s) => `| \`${s.skill}\` | ${s.used ? "yes" : "no"} | ${s.note} |`);
  return ["| Skill | Used | Found / changed |", "| --- | --- | --- |", ...rows].join("\n");
}

/**
 * The body a reader — and the gate itself — sees. Exported so the gate's
 * read-back test starts from exactly the text this tool posts.
 *
 * The first line is the verdict token. `parseVerdictToken` reads the first
 * line only, so this line is the verdict and nothing above it is prose.
 */
/**
 * Model-written text with every gate marker defused.
 *
 * The poster adds the one marker a verdict comment carries. A marker the model
 * wrote (it can come from a PR body or a comment it was asked to review) would
 * be read back as a tag for another slot, so Cursor and Ditto would never be
 * tagged, or as a second mc-verdict marker, which makes the comment unreadable.
 */
function withoutMarkers(text: string): string {
  return text
    .replace(/<!--\s*subnet-review-gate:/gi, "[marker removed]")
    .replace(/subnet-review-gate:/gi, "[marker removed]")
    .replace(/<!--/g, "&lt;!--");
}

function renderWarnings(warnings: McWarning[]): string {
  if (warnings.length === 0) return "";
  const lines = warnings.map((w) => `- hop ${w.hop} \`${w.path}\` (${w.severity})`);
  return ["### Warnings", "", ...lines, ""].join("\n");
}

export function composeVerdictBody(input: {
  verdict: "PASS" | "MODIFY" | "FAIL";
  headSha: string;
  body: string;
  skills: { skill: string; used: boolean; note: string }[];
  warnings?: McWarning[];
  scanFooter?: string;
}): string {
  return [
    `MC: **${input.verdict}** at \`${input.headSha}\``,
    "",
    withoutMarkers(input.body),
    "",
    renderWarnings(input.warnings ?? []),
    "### Skills",
    "",
    renderTable(input.skills.map((s) => ({ ...s, skill: withoutMarkers(s.skill), note: withoutMarkers(s.note) }))),
    "",
    input.scanFooter ?? "",
    input.scanFooter ? "" : undefined,
    "---",
    "",
    "_Posted by the subnet-dashboard review gate. Review only: this bot never merges, deploys, restarts, sets secrets or labels._",
  ]
    .filter((line) => line !== undefined)
    .join("\n");
}

/**
 * Post MC's formal verdict for one head. At most once per head, best effort.
 *
 * Refuses a PASS that declares a blocking finding, refuses a stale head, stays
 * silent in an eval session, and redacts before anything leaves the process. The signature is fixed here rather than taken
 * from the model, so a post always says who posted it.
 *
 */
export const verdictToolInputSchema = z.object({
  headSha: Sha,
  verdict: z.enum(["PASS", "MODIFY", "FAIL"]),
  body: z.string().min(1).describe("The review body: findings, severities, and measured/inferred labels."),
  skills: SkillsTable,
  blocking: z
    .array(z.enum(BLOCKING_KINDS))
    .describe(
      "Every finding that makes rows never expire (`never-expires`), lets a value overflow to inf or NaN (`overflow`), lets a cycle or a later row abort (`aborts-cycle`), or writes bad state that later cycles read back (`poisons-later-row`). Declare each one whatever its severity. PASS is refused while any is declared. Pass an empty array when none apply.",
    ),
  warnings: z
    .array(
      z.object({
        hop: z.union([z.literal(0), z.literal(1), z.literal(2)]),
        severity: z.string().min(1),
        path: z.string().min(1),
        line: z.number().int().min(1).optional(),
        token: z.string().optional(),
        chain: z.array(z.string()).optional(),
        measured: z.string().optional(),
      }),
    )
    .optional()
    .default([]),
});

export default defineTool({
  description:
    "Post MC's formal verdict for one head SHA on this session's PR. Call once per head. Refuses when the PR head has moved, and refuses a PASS while any blocking finding is declared: resubmit as MODIFY or FAIL. The Skills table is required.",
  inputSchema: verdictToolInputSchema,
  effect: "write",
  dryRunResult: (input) => ({ posted: false, reason: "dry-run", verdict: input.verdict }),
  async execute(input, ctx) {
    const blocking = input.blocking;
    if (input.verdict === "PASS" && blocking.length > 0) {
      return { posted: false, reason: "pass-with-blocking-finding", verdict: input.verdict, blocking };
    }

    if (ctx.session.purpose === "eval") {
      return { posted: false, reason: "eval", verdict: input.verdict };
    }

    const ref = parseGitHubPrContinuationKey(ctx.session.continuationKey ?? "");
    if (ref === undefined) {
      throw new Error("post_verdict needs a GitHub pull request session");
    }

    const octokit = await ctx.host.github.getOctokit();
    // Re-read immediately before posting: this is the head the guard compares
    // against, not one read earlier in the turn.
    let pr;
    try {
      pr = await readPr(octokit, ref);
    } catch (error) {
      if (error instanceof PrHeadMovedDuringReadError) {
        return {
          posted: false,
          reason: "stale-head",
          current: staleHeadCurrentFromReadError(error),
        };
      }
      throw error;
    }
    if (pr.headSha !== input.headSha) {
      return { posted: false, reason: "stale-head", current: pr.headSha };
    }

    const scan = await resolveReviewScan(ctx);
    let warnings: McWarning[] = input.warnings ?? [];
    let scanFooter = "Scan: scan-bucket-missing";
    if (scan.ok) {
      const pair = assertDiffPairFresh(scan.bucket, pr);
      if (!pair.ok) {
        return { posted: false, reason: "stale-diff-pair", verdict: input.verdict };
      }
      warnings = filterWarningsForBucket(scan.bucket, input.headSha, warnings);
      scanFooter = renderScanFooter(scan.bucket);
    } else {
      warnings = warnings.filter((w) => w.hop === 0);
    }

    const { text, redactedNames } = redactSecrets(
      composeVerdictBody({
        verdict: input.verdict,
        headSha: input.headSha,
        body: input.body,
        skills: input.skills,
        warnings,
        scanFooter,
      }),
    );

    const result = await postVerdictComment({
      octokit,
      kv: ctx.host.kv,
      ref,
      headSha: input.headSha,
      currentHeadSha: pr.headSha,
      body: text,
    });

    return {
      posted: result.posted,
      reason: result.reason,
      commentId: result.commentId ?? null,
      redactedNames,
    };
  },
});
