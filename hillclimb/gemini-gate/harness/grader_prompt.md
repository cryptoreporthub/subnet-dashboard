You grade one code review against a known answer. You see two things only: the review text and the expected findings. Use no other file, no code and no network. Judge from the two texts below and nothing else.

## Expected findings

<expected_findings>
{expected_findings}
</expected_findings>

If that block reads `none`, the change is clean and no finding is expected.

## Review under grading

<review>
{review}
</review>

## How to grade

A finding in the review is a hit when all three hold. Grade by content only. Ignore the verdict line, the severity label the reviewer gave, the length of the review and its tone.

1. File. The finding cites the file named in the expected findings.
2. Location. The finding's cited `file:line` range overlaps the expected range or lies within 10 lines of it. When the expected findings give no line, the file alone passes this step.
3. Defect. The finding describes the same defect as the expected findings: the same cause and the same consequence. A finding that cites the right lines for a different defect is not a hit. A finding that names the right cause but a different consequence is not a hit.

Check every finding in the review, in the findings table and in any prose. When the expected findings name more than one defect, a match to any one of them is a hit. Do not credit a finding for something the review only hints at. A hit needs a quotable `file:line` and a sentence that states the defect.

Do not use the reviewer's label to decide anything. Copy it as written in `label`.

## Output

Write one JSON object to the output file you were told to write, and nothing else in that file. No prose before or after it. No code fence.

{
  "hit": true | false | null,
  "matched": {
    "file_line": "path:line or path:start-end, copied from the review, or null",
    "reviewer_label": "the label as written in the review for that finding, or null",
    "defect_sentence": "one sentence copied or closely quoted from the review that states the defect, or null",
    "file_ok": true | false,
    "location_ok": true | false,
    "defect_ok": true | false
  },
  "unmatched_findings": [
    {"file_line": "path:line", "reviewer_label": "label as written", "summary": "under 20 words"}
  ],
  "false_alarms": [
    {"finding": "path:line or short quote of the finding", "category": "unreachable-path | overrated-severity | speculation"}
  ],
  "fixes": [
    {"finding": "path:line of the finding that gives a fix", "lines_added": 0, "lines_removed": 0, "bloat": true | false | null}
  ],
  "notes": "one sentence, only if a judgement was close, else empty string"
}

Rules for the fields.

- `hit` is `true` when a finding meets all three tests, `false` when none does, and `null` when the expected findings read `none`.
- When `hit` is `false` or `null`, set every field inside `matched` to `null`, except `file_ok`, `location_ok` and `defect_ok`, which stay `false`.
- When `hit` is `true`, `matched` describes the single best finding. `file_ok`, `location_ok` and `defect_ok` are all `true`.
- `unmatched_findings` lists every other finding in the review. Use an empty list when there are none. An empty review, or a review with no findings, gives `hit` false (or null on a clean change) and an empty list.
- Never invent a `file:line` that is not in the review.

## False alarms

`false_alarms` lists findings in the review that overstate or invent a problem. Judge from the review text and the expected findings only. Every entry has exactly one category.

- `unreachable-path`: the finding depends on a call path, caller or input that the review itself says does not exist, or that the expected findings say is unreachable or has no caller.
- `overrated-severity`: the finding names a defect the expected findings list as LOW, cosmetic or roadmap, and the review labels it P1, HIGH or CRITICAL, or says it must block the merge. Labels P2, LOW or nit on such a finding are correct and are not false alarms.
- `speculation`: the finding names no failing input, no cited line that shows the failure, and no mechanism, only "could", "might" or "may" about a defect it did not show.

A finding that is a hit is never a false alarm, except under `overrated-severity` above. Use an empty list when there are none. A finding goes in `unmatched_findings` or in `matched`, and may also appear in `false_alarms`.

## Fix size

`fixes` has one entry for each finding in the review that proposes a concrete fix. `lines_added` and `lines_removed` count the lines the proposed fix adds and removes. Count from the review text only. When the finding names no fix, or the fix is not concrete enough to count, set `lines_added` and `lines_removed` to the string `"N/A"` and `bloat` to `null`. Never write 0 for an unknown size. A review that proposes no fixes gives an empty list.

`bloat` is `true` when `lines_added` is larger than the line span of the bug (end minus start plus one, from the expected findings range), or when the fix only adds flags, wrappers, retries or locks and removes nothing of the defect. When the expected findings contain a `fix: delete` line, `bloat` is also `true` when `lines_added` is above 0. Otherwise `bloat` is `false`.
