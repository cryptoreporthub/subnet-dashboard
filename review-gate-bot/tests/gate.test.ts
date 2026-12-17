import assert from "node:assert/strict";
import test from "node:test";
import { terminalTitle } from "../bot/lib/check.js";
import { suiteKey } from "../bot/lib/gh.js";
import { collectPinnedVerdicts, type CommentLike, type ReviewLike } from "../bot/lib/verdicts.js";
import {
  computeGate,
  cursorDittoTagKey,
  gateActions,
  needsReviewTurn,
  prKey,
  replitAskKey,
  replitTagBody,
  replitTagKey,
  verdictAt,
  type GateInput,
  type PinnedVerdict,
} from "../bot/lib/gate.js";

const HEAD = "a".repeat(40);
const OTHER = "b".repeat(40);
const BASE = "c".repeat(40);

function input(overrides: Partial<GateInput> = {}): GateInput {
  return { headSha: HEAD, verdicts: [], suite: "missing", ...overrides };
}

function v(
  reviewer: PinnedVerdict["reviewer"],
  verdict: PinnedVerdict["verdict"],
  headSha = HEAD,
): PinnedVerdict {
  return { reviewer, verdict, headSha };
}

/** When the tag went up, and when a verdict was said, for the tests that order the two. */
const TAG_AT = "2026-10-28T10:00:00Z";
const BEFORE_TAG = "2026-10-28T09:00:00Z";
const AFTER_TAG = "2026-10-28T11:00:00Z";

function said(verdict: PinnedVerdict, at: string): PinnedVerdict {
  return { ...verdict, at };
}

test("a head with no MC verdict waits on Cursor and Ditto but still needs an MC turn", () => {
  const gate = computeGate(input());
  assert.equal(gate.next, "await_cursor_ditto");
  assert.equal(needsReviewTurn(gate), true);
});

test("MC PASS alone waits for Cursor and Ditto, never tags Replit", () => {
  const gate = computeGate(input({ verdicts: [v("mc", "PASS")] }));
  assert.equal(gate.next, "await_cursor_ditto");
  assert.notEqual(gate.next, "tag_replit");
});

test("two of three formal passes never reach tag_replit", () => {
  const gate = computeGate(input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS")] }));
  assert.equal(gate.next, "await_cursor_ditto");
});

test("three passes with no suite result must run the suite", () => {
  const gate = computeGate(
    input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")] }),
  );
  assert.equal(gate.next, "run_suite");
});

test("RD-01: compare_blocked stops before run_suite and gateActions does not run the suite", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "missing",
      compareBlocked: true,
    }),
  );
  assert.equal(gate.next, "compare_blocked");
  const actions = gateActions(gate, false);
  assert.equal(actions.runSuite, false);
});

test("RD-02: compare_blocked uses a distinct terminal title via gateConclusion + terminal pipeline", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "missing",
      compareBlocked: true,
    }),
  );
  assert.equal(gate.next, "compare_blocked");
  assert.equal(terminalTitle(gate, "action_required"), "Compare blocked");
});

test("three passes and a regressed suite does not tag Replit", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "regressed",
    }),
  );
  assert.equal(gate.next, "run_suite");
});

test("three passes and a clean suite tags Replit exactly once", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "clean",
    }),
  );
  assert.equal(gate.next, "tag_replit");
});

test("a carried suite counts as clean for the gate", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "carried",
    }),
  );
  assert.equal(gate.next, "tag_replit");
});

test("after the Replit tag the gate waits for the Replit verdict", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "clean",
      replitTaggedForSha: HEAD,
    }),
  );
  assert.equal(gate.next, "await_replit");
});

test("Replit PASS at the same head, said after the tag, makes the PR mergeable", () => {
  const gate = computeGate(
    input({
      verdicts: [
        v("mc", "PASS"),
        v("cursor", "PASS"),
        v("ditto", "PASS"),
        said(v("replit", "PASS"), AFTER_TAG),
      ],
      suite: "clean",
      replitTaggedForSha: HEAD,
      replitTaggedAt: TAG_AT,
    }),
  );
  assert.equal(gate.next, "mergeable");
});

test("a Replit PASS said before this head's tag does not count, so the gate still waits for Replit", () => {
  // Replit could have passed this head before the tag existed. That pass was not an answer to the tag.
  const gate = computeGate(
    input({
      verdicts: [
        v("mc", "PASS"),
        v("cursor", "PASS"),
        v("ditto", "PASS"),
        said(v("replit", "PASS"), BEFORE_TAG),
      ],
      suite: "clean",
      replitTaggedForSha: HEAD,
      replitTaggedAt: TAG_AT,
    }),
  );
  assert.equal(gate.next, "await_replit");
  assert.equal(gate.replit, "missing");
});

test("a Replit PASS with no recorded time does not count once the head is tagged", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS"), v("replit", "PASS")],
      suite: "clean",
      replitTaggedForSha: HEAD,
      replitTaggedAt: TAG_AT,
    }),
  );
  assert.equal(gate.next, "await_replit");
});

test("an earlier Replit FAIL still blocks, even though it was said before the tag", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS"), said(v("replit", "FAIL"), BEFORE_TAG)],
      suite: "clean",
      replitTaggedForSha: HEAD,
      replitTaggedAt: TAG_AT,
    }),
  );
  assert.equal(gate.next, "blocked");
});

test("a Replit PASS said after the tag wins over an earlier MODIFY", () => {
  const gate = computeGate(
    input({
      verdicts: [
        v("mc", "PASS"),
        v("cursor", "PASS"),
        v("ditto", "PASS"),
        said(v("replit", "MODIFY"), BEFORE_TAG),
        said(v("replit", "PASS"), AFTER_TAG),
      ],
      suite: "clean",
      replitTaggedForSha: HEAD,
      replitTaggedAt: TAG_AT,
    }),
  );
  assert.equal(gate.next, "mergeable");
});

test("a Replit tag recorded against another head does not count", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "clean",
      replitTaggedForSha: OTHER,
    }),
  );
  assert.equal(gate.next, "tag_replit");
  assert.equal(gate.replitTagged, false);
});

test("a new head resets every verdict", () => {
  const stale: PinnedVerdict[] = [
    v("mc", "PASS", OTHER),
    v("cursor", "PASS", OTHER),
    v("ditto", "PASS", OTHER),
    v("replit", "PASS", OTHER),
  ];
  const gate = computeGate({ headSha: HEAD, verdicts: stale, suite: "clean" });
  assert.equal(gate.mc, "missing");
  assert.equal(gate.cursor, "missing");
  assert.equal(gate.ditto, "missing");
  assert.equal(gate.replit, "missing");
  assert.equal(gate.next, "await_cursor_ditto");
});

test("any FAIL blocks, whatever else passed", () => {
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "FAIL")],
      suite: "clean",
    }),
  );
  assert.equal(gate.next, "blocked");
});

test("T-merge-conclusion-invariant: MC variant does not change mergeable next", () => {
  const common = {
    suite: "clean" as const,
    replitTaggedForSha: HEAD,
    replitTaggedAt: TAG_AT,
    verdicts: [said(v("replit", "PASS"), AFTER_TAG), v("cursor", "PASS"), v("ditto", "PASS")],
  };
  for (const mc of ["missing", "PASS", "MODIFY", "FAIL"] as const) {
    const verdicts = mc === "missing" ? common.verdicts : [v("mc", mc), ...common.verdicts];
    const gate = computeGate(input({ ...common, verdicts }));
    assert.equal(gate.next, "mergeable", `mc=${mc}`);
  }
});

test("T-replit-tag-no-false-mc: replit tag copy never claims MC passed", () => {
  for (const suite of ["clean", "carried"] as const) {
    const text = replitTagBody(HEAD, suite);
    assert.doesNotMatch(text, /\bMC\b/);
    assert.match(text, /Cursor and Ditto passed/);
  }
});

test("MODIFY from a reviewer holds the gate at the awaiting step, not blocked", () => {
  const gate = computeGate(input({ verdicts: [v("mc", "PASS"), v("cursor", "MODIFY")] }));
  assert.equal(gate.next, "await_cursor_ditto");
});

test("the latest verdict at a head wins", () => {
  // Times required: without them, disagreeing verdicts are simultaneous and fail closed.
  const verdicts = [
    { reviewer: "cursor" as const, headSha: HEAD, verdict: "MODIFY" as const, at: "2026-11-04T09:00:00Z" },
    { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const, at: "2026-11-04T10:00:00Z" },
  ];
  assert.equal(verdictAt(verdicts, "cursor", HEAD), "PASS");
});

test("no times: FAIL then PASS gives FAIL", () => {
  const untimedFail = { reviewer: "cursor" as const, headSha: HEAD, verdict: "FAIL" as const };
  const untimedPass = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const };
  assert.equal(verdictAt([untimedFail, untimedPass], "cursor", HEAD), "FAIL");
});

test("no times: all PASS gives PASS", () => {
  const a = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const };
  const b = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const, at: "" };
  assert.equal(verdictAt([a, b], "cursor", HEAD), "PASS");
});

test("untimed PASS plus timed MODIFY gives MODIFY", () => {
  const untimedPass = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const };
  const timedModify = { reviewer: "cursor" as const, headSha: HEAD, verdict: "MODIFY" as const, at: "2026-11-04T10:00:00Z" };
  assert.equal(verdictAt([untimedPass, timedModify], "cursor", HEAD), "MODIFY");
});

test("a FAIL with no readable time is not hidden by a timed PASS", () => {
  const untimedFail = { reviewer: "cursor" as const, headSha: HEAD, verdict: "FAIL" as const };
  const timedPass = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const, at: "2026-11-04T10:00:00Z" };
  assert.equal(verdictAt([untimedFail, timedPass], "cursor", HEAD), "FAIL");
});

test("a timed FAIL is not hidden by a PASS with no readable time", () => {
  const timedFail = { reviewer: "cursor" as const, headSha: HEAD, verdict: "FAIL" as const, at: "2026-11-04T09:00:00Z" };
  const untimedPass = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const };
  assert.equal(verdictAt([timedFail, untimedPass], "cursor", HEAD), "FAIL");
});

test("a timed PASS is not hidden by a FAIL with no readable time", () => {
  const timedPass = { reviewer: "cursor" as const, headSha: HEAD, verdict: "PASS" as const, at: "2026-11-04T10:00:00Z" };
  const untimedFail = { reviewer: "cursor" as const, headSha: HEAD, verdict: "FAIL" as const };
  assert.equal(verdictAt([timedPass, untimedFail], "cursor", HEAD), "FAIL");
});

test("verdictAt ignores another reviewer and another head", () => {
  const verdicts = [v("ditto", "PASS"), v("cursor", "PASS", OTHER)];
  assert.equal(verdictAt(verdicts, "cursor", HEAD), "missing");
});

test("tag, ask and suite keys are distinct per slot and per head", () => {
  const pr = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1515 };
  assert.notEqual(cursorDittoTagKey(pr, HEAD), replitTagKey(pr, HEAD));
  assert.notEqual(replitTagKey(pr, HEAD), replitAskKey(pr, HEAD));
  assert.notEqual(cursorDittoTagKey(pr, HEAD), cursorDittoTagKey(pr, OTHER));
  assert.notEqual(cursorDittoTagKey(pr, HEAD), cursorDittoTagKey({ ...pr, number: 1516 }, HEAD));
  assert.notEqual(suiteKey(pr, HEAD, BASE), suiteKey(pr, OTHER, BASE));
  assert.notEqual(suiteKey(pr, HEAD, BASE), suiteKey(pr, HEAD, OTHER));
});

test("the same PR number in another repository has its own tag, ask and suite keys", () => {
  const pr = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1515 };
  const other = { ...pr, owner: "someone-else" };
  assert.notEqual(cursorDittoTagKey(pr, HEAD), cursorDittoTagKey(other, HEAD));
  assert.notEqual(replitTagKey(pr, HEAD), replitTagKey(other, HEAD));
  assert.notEqual(replitAskKey(pr, HEAD), replitAskKey(other, HEAD));
  assert.notEqual(suiteKey(pr, HEAD, BASE), suiteKey(other, HEAD, BASE));
});

test("a PR's key tells two repositories' PR 1522 apart and is stable for one PR", () => {
  const ours = { owner: "cryptoreporthub", repo: "subnet-dashboard", number: 1522 };
  const other = { owner: "someone-else", repo: "subnet-dashboard", number: 1522 };
  assert.notEqual(prKey(ours), prKey(other));
  assert.equal(prKey(ours), prKey({ ...ours }));
});

// --- Finding 8: the draft guard, for every delivery ----------------------

test("the suite is run by the gate itself at run_suite, and never for a draft", () => {
  const due = computeGate(input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")], suite: "missing" }));
  assert.equal(due.next, "run_suite");
  assert.equal(gateActions(due, false).runSuite, true);
  assert.equal(gateActions(due, true).runSuite, false);

  const recorded = computeGate(
    input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")], suite: "clean" }),
  );
  assert.equal(gateActions(recorded, false).runSuite, false, "a recorded suite is not run again");
});

test("a draft is never tagged, asked about or reviewed, at any gate state", () => {
  const states = [
    input(),
    input({ verdicts: [v("mc", "PASS")] }),
    input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")], suite: "clean" }),
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "clean",
      replitTaggedForSha: HEAD,
    }),
    input({ verdicts: [v("cursor", "FAIL")] }),
  ];
  for (const gateInput of states) {
    const state = computeGate(gateInput);
    const actions = gateActions(state, true);
    assert.equal(actions.draft, true);
    assert.equal(actions.tagCursorDitto, false, `draft tagged at ${state.next}`);
    assert.equal(actions.tagReplit, false);
    assert.equal(actions.askReplit, false);
    assert.equal(actions.needsReviewTurn, false, `draft reviewed at ${state.next}`);
  }
});

test("a non-draft is tagged and asked exactly as the gate allows", () => {
  const tagReplitState = computeGate(
    input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")], suite: "clean" }),
  );
  const atTag = gateActions(tagReplitState, false);
  assert.equal(atTag.tagCursorDitto, true);
  assert.equal(atTag.tagReplit, true);
  assert.equal(atTag.askReplit, true);

  const awaitReplitState = computeGate(
    input({
      verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")],
      suite: "clean",
      replitTaggedForSha: HEAD,
    }),
  );
  const atAwait = gateActions(awaitReplitState, false);
  assert.equal(atAwait.tagReplit, false, "the tag is not posted twice");
  assert.equal(atAwait.askReplit, true, "a failed ask is retried from await_replit");
});

test("a blocked gate posts no tag", () => {
  const actions = gateActions(computeGate(input({ verdicts: [v("cursor", "FAIL")] })), false);
  assert.equal(actions.tagCursorDitto, false);
  assert.equal(actions.tagReplit, false);
  assert.equal(actions.askReplit, false);
});

test("a model turn is spent only when MC has no verdict at this head", () => {
  assert.equal(needsReviewTurn(computeGate(input())), true, "no MC verdict: review it");
  assert.equal(
    needsReviewTurn(computeGate(input({ verdicts: [v("mc", "PASS")] }))),
    false,
    "MC already passed: the gate is waiting on the others, not on MC",
  );
  assert.equal(
    needsReviewTurn(computeGate(input({ verdicts: [v("mc", "MODIFY")] }))),
    false,
    "MC already said MODIFY: post_verdict is at-most-once, so a second review posts nothing",
  );
});

test("two verdicts from one reviewer said at the same instant, disagreeing, are not trusted as a PASS", () => {
  // The order of two same-instant verdicts is not known, so neither can be taken as the latest.
  const gate = computeGate(
    input({
      verdicts: [v("mc", "PASS"), said(v("cursor", "MODIFY"), BEFORE_TAG), said(v("cursor", "PASS"), BEFORE_TAG), v("ditto", "PASS")],
      suite: "clean",
    }),
  );
  assert.notEqual(gate.cursor, "PASS");
  assert.equal(gate.next, "await_cursor_ditto");
});

/**
 * Cursor's verdict as GitHub hands it over: one MODIFY review and one PASS comment, from the same
 * bot, with ids from separate counters. Run through the real collector, then the gate.
 */
function cursorGate(reviewAt: string, commentAt: string, reviewId: number, commentId: number) {
  const bot = { login: "cursor[bot]", type: "Bot" };
  const reviews: ReviewLike[] = [
    { id: reviewId, body: "needs work", state: "CHANGES_REQUESTED", submittedAt: reviewAt, commitId: HEAD, user: bot },
  ];
  const comments: CommentLike[] = [
    { id: commentId, body: `PASS at \`${HEAD}\``, createdAt: commentAt, user: bot, performedViaGithubApp: null },
  ];
  const verdicts = collectPinnedVerdicts({ reviews, comments }).map((p) => ({ reviewer: p.reviewer, headSha: p.headSha, verdict: p.verdict, at: p.at }));
  return computeGate(input({ verdicts, suite: "clean" }));
}

test("a review and a comment said in the same second never settle as PASS, whichever id is larger", () => {
  const at = "2026-10-28T17:00:00Z";
  assert.notEqual(cursorGate(at, at, 100, 900).cursor, "PASS", "comment id larger");
  assert.notEqual(cursorGate(at, at, 900, 100).cursor, "PASS", "review id larger");
});

test("the same instant written two ways is still a tie, so a stale PASS cannot win it", () => {
  const second = "2026-10-28T17:00:00Z";
  const offset = "2026-10-28T17:00:00.000+00:00";
  assert.notEqual(cursorGate(second, offset, 100, 900).cursor, "PASS", "comment id larger");
  assert.notEqual(cursorGate(second, offset, 900, 100).cursor, "PASS", "review id larger");
  assert.notEqual(cursorGate(offset, second, 100, 900).cursor, "PASS", "formats swapped, comment id larger");
  assert.notEqual(cursorGate(offset, second, 900, 100).cursor, "PASS", "formats swapped, review id larger");
});

test("a MODIFY with an unreadable time is not buried under a later PASS", () => {
  assert.notEqual(cursorGate("", "2026-10-28T17:00:00Z", 100, 900).cursor, "PASS", "no time at all");
  assert.notEqual(cursorGate("not a time", "2026-10-28T17:00:00Z", 900, 100).cursor, "PASS", "garbled time");
});

test("a suite that needs Joshua stops the gate there: no suite run, no tag, and a waiting check", () => {
  const state = computeGate(input({ verdicts: [v("mc", "PASS"), v("cursor", "PASS"), v("ditto", "PASS")], suite: "needs-joshua", suiteDetail: "pytest.ini" }));
  assert.equal(state.next, "needs_joshua");
  assert.equal(state.suiteDetail, "pytest.ini");
  const actions = gateActions(state, false);
  assert.equal(actions.runSuite, false, "a refused suite is not run again");
  assert.equal(actions.tagReplit, false);
});

