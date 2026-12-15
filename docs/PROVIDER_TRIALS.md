# Provider trials

`provider_trial.py` translates chosen chapters through another provider so that its
translation can be compared with production before anything moves to it. A trial uses
the exact production translation messages but never touches a novel's production state.
Production translation, review and glossary work keep running through the
[production provider backends](PRODUCTION_PROVIDER_BACKENDS.md).

```powershell
python provider_trial.py --novel <id> --provider refuseless --chapters 1-10 --budget-usd 0.2
python chapter_review.py --novel <id> --chapters 1-10 --budget-usd 0.5 --run trial_refuseless --english-dir output/provider_trials/refuseless/chapters
```

The second command reviews the trial's English with the normal [chapter review](CHAPTER_REVIEW.md),
so its findings can be counted against a review of the committed chapters for the same range.
Adding `--provider refuseless` to `chapter_review.py` sends the review itself to the trial
provider instead of Command Code (same prompts, journal, budget and pause handling, priced at
the trial provider's rates and with no peak hours), so the reviewer can be tried there too.

## What a trial reads and writes

- **Reads:** the novel's source chapters (`data/chapters.json`), its glossary, its profile and
  its `translation_addendum.txt`. The request is built by
  `build_production_translation_messages`, the same function production uses, with no
  continuity summary.
- **Writes only** under `output/provider_trials/<run>/`:
  - `chapters/NNNN.md`: the English;
  - `chapters/NNNN.json`: the provider, model, finish reason, token usage, cost, retries and
    character counts;
  - `session.json`: the run's session id (see below);
  - `summary_FFFF_LLLL.json`: what was translated, what was not and why, the spend, and the
    headers sent.
- **Never touches:** progress, pending files, committed chapters, the glossary, or the paid
  request journal.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--novel` | required | The novel's id |
| `--provider` | required | An entry in `TRIAL_PROVIDERS` |
| `--chapters` | required | One chapter or a range such as `1-10` |
| `--budget-usd` | required | The most this run may spend |
| `--run` | the provider's name | Folder name under `output/provider_trials/` |
| `--reasoning-effort` | `low` | `low`, `medium`, `high`, or `none` to send no reasoning setting |
| `--parallel` | 15 | Chapters sent at once, never more than the provider's `max_concurrent` |
| `--resend-unanswered` | off | Send once more the chapters whose earlier answer was lost |
| `--session-header` | the provider's setting | Header that carries the run's session id; `""` sends none |

The API key is read from the provider's environment variable (`REFUSELESS_API_KEY` for
`refuseless`) and is redacted from the printed summary.

## Safety

- **No double spending.** A chapter with a saved answer is never sent again; rerunning the
  same command only sends what is missing.
- **Lost answers.** Before a chapter is sent, a `NNNN.sent` marker is written; it is removed
  when the answer is saved. A chapter whose marker remains (the run stopped mid-request) is
  skipped on later runs unless `--resend-unanswered` is given, so a possibly-paid request is
  only ever repeated on purpose.
- **Retries.** A definite provider error (429, 500, 502, 503, 504) is retried up to 3 times,
  waiting 5, 10 and 20 seconds. A timeout or dropped connection gets one resend. Every retry
  is listed in the chapter's record.
- **Budget.** Before each chapter is sent, its worst case (the prompt at about one token per
  two characters, plus 50,000 output tokens) is reserved against `--budget-usd`; the actual
  cost from the returned usage replaces it. Once the next reservation would pass the cap,
  remaining chapters are reported as "budget reached".
- **Pause.** While `pause.flag` exists in the novel's folder, no new chapter is sent.

## Request headers

Every request says what it is.

- **User agent.** Always `NovelTranslator/<version> (provider-trial; batch translation)`, with the
  version taken from the installed package (`dev` when it is not installed). It names the
  program and its purpose; it carries no personal or project details.
- **Session header.** Sent only when the provider's entry sets `session_header`, or the run
  passes `--session-header <name>`. The run's id is a random UUID created on first use and kept
  in `session.json`, so a stopped and resumed run keeps sending the same id; a new `--run`
  name starts a new session. `--session-header ""` turns the header off even for a provider
  that sets one.

`request_headers()` builds both headers, `trial_session_id()` creates or reuses the id, and
`openai_sender()` passes them to the OpenAI client as default headers for every request.
`chapter_review.py --provider <trial>` sends the same two headers, with one session id per
review run kept in `output/review/<run>/session.json`.

## Adding a provider

Add an entry to `TRIAL_PROVIDERS` in `provider_trial.py`:

| Field | Meaning |
|---|---|
| `name` | The value given to `--provider` |
| `base_url` | The provider's OpenAI-compatible base URL |
| `model` | The model id the provider expects |
| `key_env` | Environment variable that holds the API key |
| `input_usd_per_million`, `output_usd_per_million`, `cache_hit_usd_per_million` | List prices, used for the budget and the recorded cost |
| `max_concurrent` | Requests the provider accepts at once on the current plan; trials and trial reviews never send more |
| `session_header` | Optional: header name for the session id, for providers that ask apps to send one |

Only add a provider whose terms allow unattended, scripted batch translation. Plans
limited to interactive coding tools do not qualify, and the headers above do not change
that: they identify the traffic honestly, they do not make it look like something else.

The one provider currently listed:

| `--provider` | Model | Key variable | Price per 1M tokens (input / output / cache hit) | At once | Session header |
|---|---|---|---|---|---|
| `refuseless` | `deepseek-v4.1-flash-fast` | `REFUSELESS_API_KEY` | $0.014 / $0.09 / $0.002 | 15 | none |
