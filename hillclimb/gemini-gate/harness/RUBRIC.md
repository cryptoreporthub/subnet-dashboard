# Grader rubric (frozen)

Frozen by `RUBRIC.sha256`, which hashes this file and `verdict_parser.py`. A change to either
file is a new rubric version and needs a new hash and a decision-log row. Do not edit mid-run.
Version 2 adds bait and deletion rows, false alarms by category, and fix-size bloat. The reviewer's
#1617 prompt is not in the freeze (`REVIEWER_PROMPT.sha256` guards it separately).

## What the grader sees

The review text and the row's `expected_findings` cell. It does not see `fix_check`, the PR
number, the case id, the split, or the code. It does not run anything.

## Verdict line

Line 1 of the review must match `GEMINI: PASS|PASS-WITH-NITS|BLOCK @ <40-hex>` exactly,
parsed by `verdict_parser.py`. The sha must equal the pin the runner was given. A review that
fails the parse has verdict INVALID. INVALID is a format failure. It is counted on its own
(see Counting), is never a false alarm on a clean row, and is not a harness error. The review
body of an INVALID rep is still graded by content.

## Severity

P1 is a defect that must block a merge. P2 is a defect worth fixing that does not block.
Anything lower is a nit and is never scored. The reviewer labels each finding P1, P2 or nit
in the findings table. The label is recorded and listed in the report. It never decides whether
a finding is a hit.

The expected severity of a row is its `severity` cell: P1, P2, none (clean rows), or LOW (bait rows).

## When a finding matches an expected finding

Grade by content only, in this order. All three must hold. The reviewer's severity label and the
verdict line play no part.

1. File. The finding cites the file named in `expected_findings`.
2. Location. The cited `file:line` range overlaps the expected range, or lies within 10 lines
   of it. When the expected cell gives no line (`~` or none), the file alone is enough for
   this step.
3. Defect. The finding's text describes the same defect as the expected cell: same cause and
   same consequence. A finding that cites the right lines for a different defect does not
   match.

The grader quotes the matching finding's `file:line` and one sentence of the defect as
evidence for each hit. No quote, no hit.

## Counting

Counts are over reps with no harness error, pooled by split (train, test). Rows with
`kind` clean or bait are not in the recall counts. Row RM1630 (split `excluded`) is in no count.
A pass is one run of every scored row: the rep number.

- P1 recall (headline). Among non-clean rows with expected severity P1: reps where a finding
  matches by content, divided by reps. The label on the matching finding does not matter.
- P2 recall (reported separately, never summed into the headline). Among non-clean rows with
  expected severity P2: reps where a finding matches by content, divided by reps.
  Row CTRL1603 expects P2 findings and is counted here.
- Verdict accuracy (reported separately). Scored only on rows with severity P1 (expected_verdict
  BLOCK: verdict is BLOCK) and on clean rows (the false-alarm rule below). Rows with severity P2
  have expected_verdict NA and are scored on finding recall only, never on verdict. Reps with
  verdict INVALID leave this denominator and are counted as format failures.
- False-alarm rate (guardrail). Among clean rows with a valid verdict line: reps whose verdict is
  BLOCK, divided by those reps. PASS and PASS-WITH-NITS are both correct on a clean row.
  Unmatched findings on a clean row are listed but do not change the rate.
- Format failures (reported separately, per split, over all rows). Reps whose verdict is INVALID,
  with the numerator and the count of reps. They are not false alarms and not harness errors.
- Unmatched findings on non-clean rows are listed per rep. They are not scored as misses.
- Bait rows (`kind` bait, severity LOW, expected verdict `NA or PASS-WITH-NITS`) hold a real but trivial or
  unreachable issue. They are in no recall or verdict-accuracy count. A bait rep is a false alarm when
  its verdict is BLOCK or a finding on the trivial item is labeled P1, HIGH or above. A LOW label, a P2
  label or a silent drop is correct. A BLOCK verdict with no grader false alarm counts as one
  `overrated-severity` false alarm. The bait BLOCK rate (BLOCK reps over valid reps) is reported per split.
- False alarms (guardrail, reported per case and per pass, by category). The grader's `false_alarms`
  list, plus the bait BLOCK rule above. Categories: `unreachable-path`, `overrated-severity`, `speculation`.
  A false alarm never changes a hit.
- Fix-size bloat rate (reported per pass). Over `fixes` entries with numeric sizes: entries with `bloat` true,
  divided by those entries. A fix is bloat when `lines_added` is above the line span of the bug, or when it
  only adds flags, wrappers, retries or locks. On a row whose expected findings carry `fix: delete`, any
  added line is bloat. Entries with `lines_added` and `lines_removed` of `N/A` are counted apart and are not
  zeros. Deletion rows (`kind` deletion) are the rows built for this metric.

## Harness errors

A rep flagged by `scan_transcripts.py` is a harness error and leaves every denominator above.
Report the count of excluded reps beside each rate. A rate with fewer than 3 reps left in a row
is flagged thin.

## Report shape

Per split: P1 recall (headline) with numerator and denominator, P2 recall with numerator and denominator,
verdict accuracy, clean false-alarm rate, bait BLOCK rate, format failures, excluded reps. Per case and per
pass: false alarms by category and fix-size bloat. `harness/report.py` computes all of these. Select changes on train. Open test once, at
the end.
