# Chapter review

`chapter_review.py` reads finished chapters against their source and lists what a careful
bilingual editor would fix: meaning errors, dropped passages, breaks of the novel's rules,
and names or terms that contradict the glossary. It uses the production model,
`deepseek/deepseek-v4.1-flash` on Command Code, and never changes a chapter. Fixes go in
afterwards, after a person or Claude has read them, with `translate.py --apply-corrections`.

```powershell
python chapter_review.py --novel <id> --chapters 11-50 --budget-usd 2
```

| Option | Default | Meaning |
|---|---|---|
| `--chapters` | required | One chapter or a range; only committed chapters are read |
| `--budget-usd` | required | The most this run may spend |
| `--parallel` | 150 | Chapters reviewed at once |
| `--reasoning` | `low` | `high` costs more and, measured, catches no more |
| `--verify` | off | Send a second request that checks each chapter's findings (`--no-verify` is the default) |
| `--run` | the range | Folder name under `output/review/` |
| `--english-dir` | committed chapters | Review English from this folder instead, such as a [provider trial](PROVIDER_TRIALS.md)'s `output/provider_trials/<run>/chapters` |

It reads only, so it can run while a translation is going.

Why low reasoning and no checking request by default: on 30 chapters of a finished novel, two reviews at
high reasoning with the checking request agreed on only 55-62% of their approved fixes, and a low-reasoning
review without it agreed with each of them just as often (59-65%), at about 60% of the cost. Any one review
finds roughly 60% of the fixable errors, so for more coverage run a second cheap review rather than a dearer one.

## What it does per chapter

1. **Free checks:** source script left in the English, fewer dialogue lines than the source,
   far fewer paragraphs, glossary terms in the source with no rendering in the English.
2. **Find:** one request with the numbered source and English paragraphs, the novel's
   `translation_addendum.txt`, and the glossary entries that occur in the chapter. Each entry shows
   whether it is locked or contextual and its note (up to 160 characters), so casing and form rules in
   the notes are followed rather than "corrected". The judge below sees the same lines. The prompt
   says the first line, the chapter heading, is settled and not to be reviewed: the engine sets the
   English heading from `data/chapter_titles.json`, and the source's own numbering may differ.
3. **Local filter:** a finding is kept only if its English occurs exactly once in the
   chapter, the fix changes it, it is not on the first (heading) line, and the source words it
   quotes are in the chapter source. A dropped finding keeps its reason in `chapters/NNNN.json`.
4. **Verify:** one more request, only when findings survived, shows each one with its
   paragraphs and asks to keep it, improve the fix, or drop it.
5. **Output** in `output/review/<run>/`:
   - `chapters/NNNN.json`: findings, verdicts and what was dropped and why;
   - `report.md`: fixes with the riskiest first (omissions, meaning, terms, rules), free
     flags, and dropped findings;
   - `candidates_<first>_<last>.json`: the kept fixes in the `--apply-corrections` format.
     Each is tied to source words found in that chapter, preferably in no other, written with
     the chapter file's line endings, grown to whole words, and dry-run so it changes its own
     chapter exactly once and no other chapter.
   - `candidates_<first>_<last>_mechanical.json` and `..._to_judge.json`: the same fixes split by
     a local check (`review_triage.py`). Mechanical ones only move a quotation into its own
     paragraph, or swap a short phrase for a locked glossary term's English that the chapter's
     source uses. Everything else (meaning, omissions, unlocked terms, style) is to judge.

## Applying the results

1. Skim `..._mechanical.json` and apply it. On ruler_of_the_martial_world, checkers agreed with
   93% of these (277 of 297); the rest were style calls such as "Jongnam" for "the Jongnam Sect".
2. Judge `..._to_judge.json` (a person, cheaper model checkers given `translation_addendum.txt`
   and the glossary, or `review_judge.py` below), then apply what survives. That is about 80% of the findings: most review
   fixes are meaning fixes that need judging.
3. Run the startup check (`production_path_preflight.py`) after applying.

## Judging with DeepSeek

    python review_judge.py --novel <id> --run <review run> --budget-usd 1

sends each reviewed chapter's candidates (mechanical ones included and marked), with the source
and English paragraphs around each, the chapter's glossary lines and `translation_addendum.txt`,
to one final judging request at high reasoning. It approves, rewords or rejects each item. A
rewording is kept only if it applies exactly once, in its own chapter; an item with no readable
decision is rejected. It writes under `output/review/<run>/judge/`: `decisions.json` (every item
with its decision and reason), `report.md`, and `approved_<first>_<last>.json` for
`translate.py --apply-corrections`. It changes no chapter: read the report, then apply.
It shares the reviewer's journal, budget, pause and off-peak handling below, so a rerun replays
recorded answers. It uses the same model family as the reviewer, so it is a weaker second
opinion than a different model or a person.

## Answers that are all reasoning

Sometimes the model spends every completion token thinking and returns no content (`content`
None, `finish_reason` "length"). Such an answer is accounted like any other and then handled once:

- the reviewer sends that find or verify request once more at low reasoning, as its own journaled
  request (`chapter_review_low`, `chapter_review_verify_low`); a chapter whose find answer is
  still empty is listed as not reviewed;
- the judge splits the chapter's items in half and judges each half once (`review_judge_half1`,
  `review_judge_half2`); items still without an answer are listed as not judged;
- `glossary_settle.py` splits the chunk into two halves the same way (`glossary_settle_split`).
  It does so for any cut-off chunk answer (`finish_reason` "length"), also one that stops
  partway through its JSON with some content: half a list of terms is not a complete answer.
  A half that is cut off again is reported as not done, and its candidates are listed under
  `not_done_terms` in the chunk's file under `output/glossary_settle/<run>/chunks/`.

Every resend is logged. Nothing is resent or split a second time, and a rerun replays all the
recorded answers, so it costs nothing and gives the same result.

## Safety and cost

- Every request goes through the paid request journal: a recorded answer is replayed, never
  sent again. A request with no recorded answer is sent once more on the next run, as in
  production. Rerunning the same command costs nothing for chapters already reviewed.
- Definite provider errors are retried with backoff and logged.
- Each request reserves its worst case (an explicit completion ceiling) before it is sent,
  so the requests in flight together never pass `--budget-usd`. A chapter refused only
  because the reservations in flight filled the cap goes again once they settle, in the same
  run, until a round makes no progress; then it is listed as not reviewed for the next run.
- `pause.flag` and the novel's `off_peak_only` hold every request, as in a translation run, and
  the run says which one it is waiting for. Remove `pause.flag` to review a paused novel.
- It writes only under `output/review/`.

A chapter whose English changed since its review is reviewed again; if its journal was
already written for the old English, review it under a new `--run`.
