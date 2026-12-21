"""Review finished chapters against their source with DeepSeek on Command Code (docs/CHAPTER_REVIEW.md).

It reads committed chapters and never changes them. Findings, a report and a list in the
`--apply-corrections` format go under output/review/<run>/. Each chapter gets one request
that finds problems and, when it found any that pass the local checks, one that verifies
them. Every request goes through the paid request journal (replay or send once), reserves
its worst-case cost before it is sent, and waits for pause.flag and the novel's off-peak
setting. Rerunning the same command replays recorded answers and sends only what is missing.

    python chapter_review.py --novel <id> --chapters 11-50 --budget-usd 2
"""
import argparse
import hashlib
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from approved_corrections import correct_chapter
from chapter_text_checks import missing_dialogue_lines
from noveltranslator_core import api_permission_blocker, atomic_write_json
from production_paid_request_journal import (PaidRequestJournalError, PaidRequestUncertainError,
                                             paid_request_journal_path, release_ambiguous_requests,
                                             request_identity, run_journaled_paid_request)
from term_repair import _normalized, term_is_present

REVISION = 1  # A saved chapter result from an older revision is reviewed again.
MODEL = "deepseek/deepseek-v4.1-flash"
FIND_TOKENS = 40000
VERIFY_TOKENS = 24000
MAX_GLOSSARY_LINES = 150
WAIT_SECONDS = 30
SOURCE_SCRIPT = re.compile(r"[㐀-鿿가-힣]")
TOKEN_EDGE = "\"'“”‘’「」『』()（）[]<>《》〈〉.,!?…·:;—-~"

FIND_PROMPT = """You review a finished English translation of one chapter of a novel against its source.
Report only real problems a careful bilingual editor would fix:
- "meaning": the English says something the source does not (wrong subject or object, negation, number, a misread word);
- "omission": a source sentence or line of dialogue with no English;
- "rule": a break of the project rules below;
- "term": a name or term rendered against the glossary below, or against the Chinese characters the source gives.
  An entry marked (locked) is settled. A note after an entry says how to use it (its case in running text, its form,
  when it applies) and outranks the bare rendering: do not report English that follows the note.
Do not report style, word choice, register, or anything that is merely stiff. A chapter with nothing wrong gets no findings.
The first line of each text is the chapter heading. It is settled: the English heading and its number are set from the
project's chapter list and may differ from the source's own numbering on purpose. Do not review or report it.
Paragraphs are numbered S1, S2… (source) and E1, E2… (English). For each problem give:
 "kind"; "s" and "e", the paragraph numbers; "source", the source words copied exactly;
 "english", the EXACT English words to replace, copied character for character from one E paragraph,
   4 to 40 words, and occurring once in the chapter (for an omission: the English sentence the missing text follows);
 "fix", the replacement for exactly those English words, fitting the sentence (for an omission: that sentence
   followed by the missing translation); "why", under 15 words.
Answer with JSON only: {"findings": [...]}"""

VERIFY_PROMPT = """You check proposed corrections to a translated chapter. For each item decide:
- "keep": the problem is real and the fix is right;
- "fix": the problem is real but the fix is wrong or awkward; give a better replacement for exactly the same English words;
- "drop": the English was already right, the item is a style preference, or you cannot tell.
Be strict: when in doubt, drop.
Answer with JSON only: {"verdicts": [{"id": 1, "verdict": "keep", "fix": "", "why": "under 15 words"}]}"""


class NoAnswer(RuntimeError):
    """Every answer to a request was all reasoning and no content, even after the one resend."""


class ReviewStop(RuntimeError):
    """The provider refused definitely; nothing was billed and the slot can be sent again."""
    definite_no_response = True


ALLOWANCE_REFUSAL = "GoatAllowanceExhausted"


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_range(value):
    match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", value or "")
    if not match:
        raise ValueError("--chapters takes a chapter or a range such as 11-50")
    first, last = int(match.group(1)), int(match.group(2) or match.group(1))
    if first < 1 or last < first:
        raise ValueError("--chapters range is empty")
    return first, last


def paragraphs(text):
    return [part.strip() for part in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if part.strip()]


def numbered(label, parts):
    return "\n\n".join(f"[{label}{index}] {part}" for index, part in enumerate(parts, 1))


def parse_json(content):
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the answer")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("the answer is not a JSON object")
    return value


MAX_NOTE_CHARACTERS = 160
SHOWN_STATUSES = ("locked", "contextual")


def glossary_line(term, entry):
    """'term = English', with the status when it is locked or contextual and a short note, so a
    checker can tell a settled form or a casing rule from a bare rendering."""
    line = f"{term} = {entry.get('english')}"
    if entry.get("status") in SHOWN_STATUSES:
        line += f" ({entry['status']})"
    note = " ".join(str(entry.get("notes") or "").split())
    if note:
        line += " - note: " + (note if len(note) <= MAX_NOTE_CHARACTERS else note[:MAX_NOTE_CHARACTERS - 1] + "…")
    return line


def chapter_glossary(entries, source):
    found = [(term, entry) for term, entry in entries.items()
             if len(term) >= 2 and term in source and entry.get("english")]
    # Shortest renderings first, as before, so a long note never pushes an entry out of the cap.
    found.sort(key=lambda item: len(f"{item[0]} = {item[1].get('english')}"))
    return [glossary_line(term, entry) for term, entry in found[:MAX_GLOSSARY_LINES]]


def local_flags(source, english, entries):
    """Free checks: leftover source script, missing dialogue, paragraph gap, glossary terms not rendered."""
    flags = []
    left = sorted(set(SOURCE_SCRIPT.findall(english)))
    if left:
        flags.append({"kind": "source_script_left", "detail": "".join(left[:40])})
    missing = missing_dialogue_lines(source, english)
    if missing:
        flags.append({"kind": "possible_missing_dialogue", "detail": f"{missing} fewer dialogue lines than the source"})
    source_count, english_count = len(paragraphs(source)), len(paragraphs(english))
    if english_count < source_count * 0.9:
        flags.append({"kind": "paragraph_gap", "detail": f"{english_count} English paragraphs for {source_count} source"})
    folded = _normalized(english)
    absent = [f"{term} = {entry['english']}" for term, entry in entries.items()
              if len(term) >= 2 and term in source and entry.get("english") and not term_is_present(entry, folded)]
    if absent:
        flags.append({"kind": "glossary_term_not_rendered", "detail": "; ".join(absent[:20])})
    return flags


def finding_problem(item, source, english):
    """Why a finding cannot be used as an exact replacement, or None."""
    old, new = item.get("english"), item.get("fix")
    if not isinstance(old, str) or not isinstance(new, str) or not old.strip() or not new.strip():
        return "missing English or fix"
    if old.strip() == new.strip():
        return "fix is the same as the English"
    text, old = english.replace("\r\n", "\n").lstrip(), old.replace("\r\n", "\n")
    if text.count(old) != 1:
        return "English not found exactly once in the chapter"
    if text.find(old) + len(old) - len(old.lstrip()) < len(text.split("\n", 1)[0]):
        return "on the heading line, which the engine sets from data/chapter_titles.json"
    tokens = [token.strip(TOKEN_EDGE) for token in str(item.get("source") or "").split()]
    if not any(len(token) >= 2 and token in source for token in tokens):
        return "source words not found in the chapter source"
    return None


def source_form(text, chapter_source, other_sources):
    """A source string from the finding that is in this chapter, preferably in no other chapter."""
    whole = (text or "").strip().strip(TOKEN_EDGE)
    if len(whole) >= 2 and whole in chapter_source and not any(whole in other for other in other_sources):
        return whole
    tokens = sorted({token.strip(TOKEN_EDGE) for token in (text or "").split()}, key=len, reverse=True)
    present = [token for token in tokens if len(token) >= 2 and token in chapter_source]
    for token in present:
        if not any(token in other for other in other_sources):
            return token
    compact = (text or "").strip()
    for width in range(6, 31, 2):
        for start in range(0, max(1, len(compact) - width + 1)):
            window = compact[start:start + width]
            if window in chapter_source and not any(window in other for other in other_sources):
                return window
    return present[0] if present else None


def file_form(raw, text):
    """The text as it appears in a chapter file, which may use CRLF line endings."""
    text = text.replace("\r\n", "\n")
    return text.replace("\n", "\r\n") if "\r\n" in raw else text


def word_edges(raw, old, new):
    """Grow old (and new with it) to whole words, as the corrections tool matches whole words only."""
    start = raw.find(old)
    end = start + len(old)
    prefix = suffix = ""
    while start > 0 and (raw[start - 1].isalnum() or raw[start - 1] in "_-") and old[:1].isalnum():
        start -= 1
        prefix = raw[start] + prefix
    while end < len(raw) and (raw[end].isalnum() or raw[end] in "_-") and old[-1:].isalnum():
        suffix += raw[end]
        end += 1
    return prefix + old, prefix + new + suffix if prefix or suffix else new


def build_candidates(kept, sources, raws, entries=None, triaged=None):
    """Turn kept findings into a dry-run-checked --apply-corrections list.

    With `triaged` (a list), each accepted replacement is also appended with its local triage:
    'dialogue_split', 'locked_term:<key>', or None when it needs judging.
    """
    from review_triage import triage
    replacements, refused = [], []
    triaged = [] if triaged is None else triaged
    for item in kept:
        chapter = item["chapter"]
        raw = raws[chapter]
        old, new = file_form(raw, item["english"]), file_form(raw, item["fix"])
        if raw.count(old) != 1:
            refused.append({**item, "refused": "English not found exactly once in the chapter file"})
            continue
        old, new = word_edges(raw, old, new)
        others = [text for number, text in sources.items() if number != chapter]
        form = source_form(item.get("source"), sources[chapter], others)
        if form is None:
            refused.append({**item, "refused": "no source words to tie the fix to"})
            continue
        replacement = {"source": [form], "old": old, "new": new}
        _, changes = correct_chapter(sources[chapter], raw, [replacement])
        elsewhere = [number for number, text in raws.items() if number != chapter
                     and form in sources[number] and correct_chapter(sources[number], text, [replacement])[1]]
        if len(changes) != 1 or elsewhere:
            reason = f"would also change chapter {elsewhere[0]}" if elsewhere else "does not apply exactly once"
            refused.append({**item, "refused": reason})
            continue
        if any(other["old"] == old and other["new"] != new for other in replacements):
            refused.append({**item, "refused": "the same English has another fix"})
            continue
        replacements.append(replacement)
        triaged.append((replacement, triage(item, sources[chapter], entries or {})))
    return replacements, refused


class Sender:
    """One journaled, budgeted, paused-when-asked Command Code request per call."""

    def __init__(self, project, client, budget, journal_dir, *, reasoning, sleep=time.sleep,
                 clock=lambda: datetime.now(timezone.utc), log=print, trial=None,
                 provider="command_code_provider", session_namespace="review"):
        from benchmark_longitudinal_capability_results import verified_reasoning_capability
        self.project, self.client, self.budget, self.journal_dir = project, client, budget, Path(journal_dir)
        # A trial provider (provider_trial.TrialProvider) replaces Command Code for this review only.
        self.trial = trial
        self.provider = provider
        self.session_namespace = session_namespace
        if trial:
            self.capability = None
        elif provider == "opencode_go":
            from opencode_go_provider import OPENCODE_GO_REASONING_CAPABILITY
            self.capability = OPENCODE_GO_REASONING_CAPABILITY
        elif provider == "command_code_provider":
            self.capability = verified_reasoning_capability(MODEL)
        else:
            raise ValueError(f"unknown review provider {provider!r}")
        if not trial and (self.capability is None or reasoning not in self.capability.levels):
            raise ValueError(f"reasoning {reasoning!r} is not verified for {provider}")
        self.reasoning, self.sleep, self.clock, self.log = reasoning, sleep, clock, log
        self.cost_usd = 0.0
        self.calls = 0
        self._lock = threading.Lock()
        self._waiting = set()

    def wait_for_permission(self):
        while True:
            # A trial provider with flat prices ignores off-peak hours; one with peak pricing waits.
            peak_priced = self.trial is not None and self.trial.peak_multiplier != 1.0
            blocker = api_permission_blocker(self.project.pause_file.exists(),
                                             self.project.config.off_peak_only and (not self.trial or peak_priced),
                                             self.clock())
            if blocker is None:
                return
            with self._lock:
                if blocker not in self._waiting:
                    self._waiting.add(blocker)
                    self.log("Waiting: pause.flag is present." if blocker == "manual_pause"
                             else "Waiting for off-peak hours; no requests are sent meanwhile.")
            self.sleep(WAIT_SECONDS)

    def ask(self, kind, chapter, messages, max_tokens, *, source_sha256, english_sha256, reasoning=None):
        if self.trial:
            return self._ask_trial(kind, chapter, messages, max_tokens, source_sha256=source_sha256,
                                   english_sha256=english_sha256, reasoning=reasoning)
        if self.provider == "opencode_go":
            return self._ask_opencode_go(kind, chapter, messages, max_tokens, source_sha256=source_sha256,
                                         english_sha256=english_sha256, reasoning=reasoning)
        from benchmark_longitudinal_provider import (build_provider_request, build_provider_request_identity,
                                                     normalize_provider_response)
        from command_code_provider_transport import account_command_code_usage, accept_command_code_response
        from production_goat_runtime import raw_response_record
        from provider_retry_policy import DefiniteProviderFailure, send_with_retries
        wire = build_provider_request(model=MODEL, messages=messages, max_output_tokens=max_tokens,
                                      reasoning_capability=self.capability, reasoning_level=reasoning or self.reasoning)
        transport = build_provider_request_identity(request_body=wire)
        identity = request_identity(operation_kind=kind, novel_id=self.project.config.id, chapter=chapter,
                                    provider="command_code_provider", model=MODEL,
                                    profile_id=self.project.config.profile, source_sha256=source_sha256,
                                    request_payload=wire, translation_sha256=english_sha256)
        attempt = {}

        def prepare():
            self.wait_for_permission()
            attempt["request_started_utc"] = self.clock().astimezone(timezone.utc).isoformat()
            return dict(attempt)

        def send():
            def send_once():
                self.budget.begin(transport.request_sha256)
                from command_code_provider_transport import with_command_code_session
                session_client = with_command_code_session(
                    self.client, f"{self.project.config.id}:{self.session_namespace or 'review'}:{kind}", chapter)
                return session_client.chat.completions.create(**wire)

            def log_retry(entry):
                self.log(f"Chapter {chapter} {kind}: provider {entry['action']} ({entry.get('status')}); retrying.")
            try:
                return send_with_retries(send_once, log=log_retry, before_retry=self.wait_for_permission,
                                         on_definite_failure=self.budget.retract)
            except DefiniteProviderFailure as exc:
                raise ReviewStop(str(exc)) from None
            except BaseException as exc:
                if getattr(exc, "definite_no_response", False) is not True:
                    self.budget.blocked = True
                raise

        @contextmanager
        def authorize():
            with self.budget.authorize(wire, attempt["request_started_utc"]):
                yield send

        result = run_journaled_paid_request(
            journal_path=paid_request_journal_path(self.journal_dir, kind, chapter), identity=identity,
            save_json=atomic_write_json, prepare_attempt=prepare, send_once=send, authorize_send=authorize,
            normalize_response=lambda raw, context: {"raw_response": raw_response_record(raw), **context})
        recorded = result["response"]
        normalized = normalize_provider_response(_reasoning_only_as_empty(recorded["raw_response"]),
                                                 request_identity=transport)
        accepted = accept_command_code_response(transport, normalized)
        stats = account_command_code_usage(MODEL, accepted.usage, recorded["request_started_utc"])
        if result["api_called"]:
            self.budget.account(stats)
            with self._lock:
                self.cost_usd += stats["cost_usd"]
                self.calls += 1
        return {"content": accepted.content, "finish_reason": accepted.finish_reason,
                "cost_usd": stats["cost_usd"], "replayed": result["replayed"]}


    def _ask_opencode_go(self, kind, chapter, messages, max_tokens, *, source_sha256, english_sha256, reasoning):
        """Journaled, budgeted OpenCode Go request using the production transport identity."""
        from benchmark_longitudinal_provider import build_provider_request
        from opencode_go_provider import (
            OPENCODE_GO_DEEPSEEK_V41_FLASH, accept_opencode_go_response, account_opencode_go_usage,
            build_opencode_go_request_identity, normalize_opencode_go_response, opencode_go_session_id,
            send_opencode_go_request_once,
        )
        from production_goat_runtime import raw_response_record
        from provider_retry_policy import DefiniteProviderFailure, send_with_retries
        wire = build_provider_request(
            model=OPENCODE_GO_DEEPSEEK_V41_FLASH, messages=messages, max_output_tokens=max_tokens,
            reasoning_capability=self.capability, reasoning_level=reasoning or self.reasoning)
        transport = build_opencode_go_request_identity(request_body=wire)
        identity = request_identity(operation_kind=kind, novel_id=self.project.config.id, chapter=chapter,
                                    provider="opencode_go", model=OPENCODE_GO_DEEPSEEK_V41_FLASH,
                                    profile_id=self.project.config.profile, source_sha256=source_sha256,
                                    request_payload=wire, translation_sha256=english_sha256)
        attempt = {}
        session_id = opencode_go_session_id(
            f"{self.project.config.id}:{self.session_namespace}:{kind}", chapter)

        def prepare():
            self.wait_for_permission()
            attempt["request_started_utc"] = self.clock().astimezone(timezone.utc).isoformat()
            return dict(attempt)

        def send():
            def send_once():
                self.budget.begin(transport.request_sha256)
                return send_opencode_go_request_once(self.client, wire, session_id=session_id)

            def log_retry(entry):
                self.log(f"Chapter {chapter} {kind}: provider {entry['action']} ({entry.get('status')}); retrying.")
            try:
                return send_with_retries(send_once, log=log_retry, before_retry=self.wait_for_permission,
                                         on_definite_failure=self.budget.retract)
            except DefiniteProviderFailure as exc:
                raise ReviewStop(str(exc)) from None
            except BaseException as exc:
                if getattr(exc, "definite_no_response", False) is not True:
                    self.budget.blocked = True
                raise

        @contextmanager
        def authorize():
            with self.budget.authorize(wire, attempt["request_started_utc"]):
                yield send

        result = run_journaled_paid_request(
            journal_path=paid_request_journal_path(self.journal_dir, kind, chapter), identity=identity,
            save_json=atomic_write_json, prepare_attempt=prepare, send_once=send, authorize_send=authorize,
            normalize_response=lambda raw, context: {"raw_response": raw_response_record(raw), **context})
        recorded = result["response"]
        normalized = normalize_opencode_go_response(_reasoning_only_as_empty(recorded["raw_response"]),
                                                    request_identity=transport)
        accepted = accept_opencode_go_response(transport, normalized)
        stats = account_opencode_go_usage(
            OPENCODE_GO_DEEPSEEK_V41_FLASH, accepted.usage, recorded["request_started_utc"])
        stats.update(provider="opencode_go", accounting="opencode_go_plan_allowance",
                     pricing_unit="usd_go_allowance_per_1m_tokens", provider_invoice_claimed=False,
                     request_sha256=transport.request_sha256)
        if result["api_called"]:
            self.budget.account(stats)
            with self._lock:
                self.cost_usd += stats["cost_usd"]
                self.calls += 1
        return {"content": accepted.content, "finish_reason": accepted.finish_reason,
                "cost_usd": stats["cost_usd"], "replayed": result["replayed"]}

    def _ask_trial(self, kind, chapter, messages, max_tokens, *, source_sha256, english_sha256, reasoning):
        """The same journaled, budgeted request sent to a trial provider and priced at its rates.

        The budget reserves each request's worst case at Command Code rates, which are higher,
        so the cap still holds.
        """
        from production_goat_runtime import raw_response_record
        from provider_retry_policy import DefiniteProviderFailure, send_with_retries
        from provider_trial import usage_cost
        trial = self.trial
        wire = {"model": trial.model, "messages": messages, "max_tokens": max_tokens,
                "reasoning_effort": reasoning or self.reasoning}
        digest = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        identity = request_identity(operation_kind=kind, novel_id=self.project.config.id, chapter=chapter,
                                    provider=trial.name, model=trial.model,
                                    profile_id=self.project.config.profile, source_sha256=source_sha256,
                                    request_payload=wire, translation_sha256=english_sha256)
        attempt = {}

        def prepare():
            self.wait_for_permission()
            attempt["request_started_utc"] = self.clock().astimezone(timezone.utc).isoformat()
            return dict(attempt)

        def send():
            def send_once():
                self.budget.begin(digest)
                body = {k: v for k, v in wire.items() if k != "reasoning_effort"}
                return self.client.chat.completions.create(
                    **body, extra_body={"reasoning_effort": wire["reasoning_effort"]})

            def log_retry(entry):
                self.log(f"Chapter {chapter} {kind}: provider {entry['action']} ({entry.get('status')}); retrying.")
            try:
                return send_with_retries(send_once, log=log_retry, before_retry=self.wait_for_permission,
                                         on_definite_failure=self.budget.retract)
            except DefiniteProviderFailure as exc:
                raise ReviewStop(str(exc)) from None
            except BaseException as exc:
                if getattr(exc, "definite_no_response", False) is not True:
                    self.budget.blocked = True
                raise

        # The budget bounds a request by an explicit completion ceiling; the provider enforces it as max_tokens.
        bounded = {k: v for k, v in wire.items() if k != "max_tokens"} | {"max_completion_tokens": max_tokens}

        @contextmanager
        def authorize():
            with self.budget.authorize(bounded, attempt["request_started_utc"]):
                yield send

        result = run_journaled_paid_request(
            journal_path=paid_request_journal_path(self.journal_dir, kind, chapter), identity=identity,
            save_json=atomic_write_json, prepare_attempt=prepare, send_once=send, authorize_send=authorize,
            normalize_response=lambda raw, context: {"raw_response": raw_response_record(raw), **context})
        raw = result["response"]["raw_response"]
        if raw.get("model") != trial.model:
            raise ReviewStop(f"{trial.name} answered with model {raw.get('model')!r}, not {trial.model!r}")
        usage = raw.get("usage") or {}
        if not isinstance(usage.get("prompt_tokens"), int) or not isinstance(usage.get("completion_tokens"), int):
            raise ReviewStop(f"{trial.name} answered without token usage")
        choice = (raw.get("choices") or [{}])[0]
        cost = usage_cost(trial, usage, result["response"].get("request_started_utc"))
        stats = {"cost_usd": cost, "prompt_tokens": usage["prompt_tokens"],
                 "completion_tokens": usage["completion_tokens"], "provider": trial.name}
        if result["api_called"]:
            self.budget.account(stats)
            with self._lock:
                self.cost_usd += cost
                self.calls += 1
        return {"content": (choice.get("message") or {}).get("content") or "",
                "finish_reason": choice.get("finish_reason"), "cost_usd": cost, "replayed": result["replayed"]}


def _reasoning_only_as_empty(raw):
    """A recorded answer whose content is None because reasoning spent every completion token
    (finish_reason "length"), with that content as "" so it is accounted and read as no answer."""
    choices = raw.get("choices") if isinstance(raw, dict) else None
    if (isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict)
            and choices[0].get("finish_reason") == "length"
            and isinstance(choices[0].get("message"), dict) and choices[0]["message"].get("content") is None):
        return {**raw, "choices": [{**choices[0], "message": {**choices[0]["message"], "content": ""}}]}
    return raw


def reasoning_only(answer):
    """True when the answer ran out of tokens before giving any content: all reasoning, no answer."""
    return answer["finish_reason"] == "length" and not (answer["content"] or "").strip()


def find_messages(source, english, rules, glossary):
    user = ("PROJECT RULES:\n" + (rules.strip() or "(none)") + "\n\nGLOSSARY (source = English):\n"
            + ("\n".join(glossary) or "(none)") + "\n\nSOURCE:\n" + numbered("S", paragraphs(source))
            + "\n\nENGLISH:\n" + numbered("E", paragraphs(english)))
    return [{"role": "system", "content": FIND_PROMPT}, {"role": "user", "content": user}]


def _around(parts, number):
    try:
        index = int(str(number).strip().lstrip("SEse")) - 1
    except ValueError:
        return ""
    return "\n".join(f"[{i + 1}] {parts[i]}" for i in range(max(0, index - 1), min(len(parts), index + 2)))


def verify_messages(items, source, english, rules):
    source_parts, english_parts = paragraphs(source), paragraphs(english)
    blocks = []
    for item in items:
        blocks.append(f"ITEM {item['id']} ({item.get('kind')}): {item.get('why', '')}\n"
                      f"SOURCE PARAGRAPHS:\n{_around(source_parts, item.get('s'))}\n"
                      f"ENGLISH PARAGRAPHS:\n{_around(english_parts, item.get('e'))}\n"
                      f"REPLACE: {item['english']}\nWITH: {item['fix']}")
    user = "PROJECT RULES:\n" + (rules.strip() or "(none)") + "\n\n" + "\n\n".join(blocks)
    return [{"role": "system", "content": VERIFY_PROMPT}, {"role": "user", "content": user}]


def ask_once_more_low(sender, kind, chapter, messages, max_tokens, record, **keys):
    """Ask; when the answer is all reasoning and no content, send it once more at low reasoning.
    The resend is its own journaled request (kind + "_low"), so both answers replay on a rerun."""
    answer = sender.ask(kind, chapter, messages, max_tokens, **keys)
    record["cost_usd"] += answer["cost_usd"]
    if reasoning_only(answer) and sender.reasoning != "low":
        sender.log(f"Chapter {chapter} {kind}: the answer was all reasoning and no content; "
                   "sending it once more at low reasoning.")
        answer = sender.ask(kind + "_low", chapter, messages, max_tokens, reasoning="low", **keys)
        record["cost_usd"] += answer["cost_usd"]
        record.setdefault("resent_low", []).append(kind)
    return answer


def review_chapter(sender, chapter, source, english, rules, entries, *, verify=True):
    """One chapter's findings, checked locally and verified. Returns the saved record."""
    keys = dict(source_sha256=sha256(source), english_sha256=sha256(english))
    record = {"revision": REVISION, "chapter": chapter, **keys, "local_flags": local_flags(source, english, entries),
              "kept": [], "dropped": [], "cost_usd": 0.0}
    answer = ask_once_more_low(sender, "chapter_review", chapter, find_messages(source, english, rules,
                               chapter_glossary(entries, source)), FIND_TOKENS, record, **keys)
    if reasoning_only(answer):
        raise NoAnswer("the answer was all reasoning and no findings, also when sent at low reasoning")
    if answer["finish_reason"] != "stop":
        record["status"] = f"no_answer_{answer['finish_reason']}"
        return record
    try:
        findings = parse_json(answer["content"]).get("findings") or []
    except (ValueError, json.JSONDecodeError) as exc:
        record["status"] = "unreadable_answer"
        record["error"] = str(exc)[:200]
        return record
    usable = []
    for index, item in enumerate(item for item in findings if isinstance(item, dict)):
        problem = finding_problem(item, source, english)
        item = {"id": index + 1, "chapter": chapter, **{k: item.get(k) for k in ("kind", "s", "e", "source", "english", "fix", "why")}}
        (record["dropped"].append({**item, "dropped": problem}) if problem else usable.append(item))
    if usable and verify:
        answer = ask_once_more_low(sender, "chapter_review_verify", chapter,
                                   verify_messages(usable, source, english, rules), VERIFY_TOKENS, record, **keys)
        verdicts = {}
        if answer["finish_reason"] == "stop":
            try:
                verdicts = {int(v.get("id")): v for v in parse_json(answer["content"]).get("verdicts") or []
                            if isinstance(v, dict) and str(v.get("id", "")).isdigit()}
            except (ValueError, json.JSONDecodeError):
                verdicts = {}
        for item in usable:
            verdict = verdicts.get(item["id"]) or {"verdict": "drop", "why": "no verdict"}
            choice = str(verdict.get("verdict", "")).lower()
            if choice == "fix" and isinstance(verdict.get("fix"), str) and verdict["fix"].strip():
                item = {**item, "fix": verdict["fix"].strip(), "verified": "fixed", "verify_why": verdict.get("why")}
            elif choice == "keep":
                item = {**item, "verified": "kept", "verify_why": verdict.get("why")}
            else:
                record["dropped"].append({**item, "dropped": "verifier: " + str(verdict.get("why") or "dropped")})
                continue
            problem = finding_problem(item, source, english)
            (record["dropped"].append({**item, "dropped": problem}) if problem else record["kept"].append(item))
    else:
        record["kept"] = [{**item, "verified": "not_verified"} for item in usable]
    record["status"] = "done"
    return record


RISK = {"omission": 0, "meaning": 1, "term": 2, "rule": 3}


def write_report(run_dir, records, candidates, refused, summary):
    lines = [f"# Chapter review: {summary['novel']} chapters {summary['chapters']}", "",
             f"- Reviewed: {summary['reviewed']} chapters, {summary['calls']} new requests, "
             f"${summary['cost_usd']:.4f} this run (replays cost nothing)",
             f"- Candidates: {len(candidates)} ready for `--apply-corrections` ({summary.get('mechanical', 0)} mechanical,"
             f" {summary.get('to_judge', 0)} to judge), {len(refused)} refused, "
             f"{sum(len(r['dropped']) for r in records)} findings dropped", ""]
    if summary.get("not_reviewed"):
        lines += ["## Not reviewed", ""] + [f"- Chapter {c}: {why}" for c, why in summary["not_reviewed"]] + [""]
    kept = sorted((item for record in records for item in record["kept"]),
                  key=lambda item: (RISK.get(item.get("kind"), 9), item["chapter"]))
    lines += ["## Fixes (riskiest first)", ""]
    refused_keys = {(item["chapter"], item["english"]) for item in refused}
    for item in kept:
        mark = " (refused: " + next(r["refused"] for r in refused if (r["chapter"], r["english"]) == (item["chapter"], item["english"])) + ")" \
            if (item["chapter"], item["english"]) in refused_keys else ""
        lines += [f"- **{item['chapter']} {item.get('kind')}**{mark}: {item.get('why') or ''}",
                  f"  - Source: {item.get('source')}", f"  - Old: {item['english']}", f"  - New: {item['fix']}"]
    lines += ["", "## Local flags (no request)", ""]
    lines += [f"- {r['chapter']} {flag['kind']}: {flag['detail']}" for r in records for flag in r["local_flags"]] or ["- none"]
    lines += ["", "## Dropped", ""]
    lines += [f"- {item['chapter']} {item.get('kind')}: {item.get('english')!r}: {item['dropped']}"
              for r in records for item in r["dropped"]] or ["- none"]
    (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def review_novel(project, client, budget, *, first, last, run_name=None, parallel=150, reasoning="high",
                 verify=True, sleep=time.sleep, clock=lambda: datetime.now(timezone.utc), log=print,
                 english_dir=None, trial=None, provider="command_code_provider"):
    """Review committed chapters first..last; returns the run summary.

    ``english_dir`` reviews English from another folder (a provider trial) instead of
    the committed chapters; only the chapters found there are reviewed.
    """
    chapter_dir = Path(english_dir) if english_dir else project.chapter_dir
    if english_dir:
        present = [n for n in range(first, last + 1) if (chapter_dir / f"{n:04d}.md").is_file()]
        if not present:
            raise ValueError(f"no English chapters {first}-{last} in {chapter_dir}")
        last_available = max(present)
    else:
        progress = json.loads(project.progress_file.read_text(encoding="utf-8"))
        last_available = progress["last_completed"]
    last = min(last, last_available)
    if last < first:
        raise ValueError(f"no committed chapters in that range (last committed: {last_available})")
    run_dir = project.root / "output" / "review" / (run_name or f"{first:04d}_{last:04d}")
    journal_dir = run_dir / "journal"
    (run_dir / "chapters").mkdir(parents=True, exist_ok=True)
    released = release_ambiguous_requests(journal_dir, next_chapter=1, save_json=atomic_write_json, max_resends=1)
    if released["released"]:
        log(f"Sending once more {len(released['released'])} request(s) that got no recorded answer.")
    sources = {item["chapter"]: item["text"] for item in json.loads(project.chapters_file.read_text(encoding="utf-8"))}
    raws = {number: (chapter_dir / f"{number:04d}.md").read_bytes().decode("utf-8")
            for number in range(first, last + 1) if (chapter_dir / f"{number:04d}.md").is_file()}
    rules = project.translation_addendum_file.read_text(encoding="utf-8") if project.translation_addendum_file.is_file() else ""
    entries = json.loads(project.glossary_file.read_text(encoding="utf-8")).get("entries", {})
    sender = Sender(project, client, budget, journal_dir, reasoning=reasoning, sleep=sleep, clock=clock, log=log,
                    trial=trial, provider=provider, session_namespace="review")
    records, not_reviewed = {}, []

    def one(chapter):
        path = run_dir / "chapters" / f"{chapter:04d}.json"
        english = raws[chapter]
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("revision") == REVISION and saved.get("english_sha256") == sha256(english):
                return chapter, saved, None
        try:
            record = review_chapter(sender, chapter, sources[chapter], english, rules, entries, verify=verify)
        except PaidRequestUncertainError:
            return chapter, None, "a request got no recorded answer; rerun to send it once more"
        except PaidRequestJournalError as exc:
            return chapter, None, f"journal: {str(exc)[:160]} (the chapter changed; review it under a new --run)"
        except ReviewStop as exc:
            return chapter, None, f"provider refused: {exc}"
        except NoAnswer as exc:
            return chapter, None, f"no answer: {exc}"
        except Exception as exc:  # Budget refusals and anything else leave the chapter for a rerun.
            return chapter, None, f"{type(exc).__name__}: {str(exc)[:160]}"
        atomic_write_json(path, record)
        log(f"Chapter {chapter}: {len(record['kept'])} kept, {len(record['dropped'])} dropped "
            f"({record['status']}, ${record['cost_usd']:.4f})")
        return chapter, record, None

    waiting = [n for n in range(first, last + 1) if n in raws]
    while waiting:
        # Requests in flight reserve their worst-case cost; a chapter refused only because those
        # reservations filled the cap goes again once they settle, until a round makes no progress.
        with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
            results = list(pool.map(one, waiting))
        retry = [chapter for chapter, record, problem in results
                 if record is None and str(problem).startswith(ALLOWANCE_REFUSAL)]
        for chapter, record, problem in results:
            if record is not None:
                records[chapter] = record
            elif chapter not in retry:
                not_reviewed.append((chapter, problem))
        if retry and len(retry) < len(waiting):
            log(f"{len(retry)} chapter(s) waited for budget room; sending them now.")
            waiting = retry
        else:
            not_reviewed += [(c, p) for c, r, p in results if c in retry]
            waiting = []
    not_reviewed.sort()
    ordered = [records[number] for number in sorted(records)]
    kept = [item for record in ordered for item in record["kept"]]
    triaged = []
    candidates, refused = build_candidates(kept, sources, raws, entries, triaged)
    label = f"{first:04d}_{last:04d}"
    atomic_write_json(run_dir / f"candidates_{label}.json", {"replacements": candidates})
    mechanical = [r for r, kind in triaged if kind]
    to_judge = [r for r, kind in triaged if not kind]
    atomic_write_json(run_dir / f"candidates_{label}_mechanical.json", {"replacements": mechanical})
    atomic_write_json(run_dir / f"candidates_{label}_to_judge.json", {"replacements": to_judge})
    summary = dict(novel=project.config.id, chapters=f"{first}-{last}", reviewed=len(ordered), calls=sender.calls,
                   cost_usd=round(sender.cost_usd, 6), candidates=len(candidates),
                   mechanical=len(mechanical), to_judge=len(to_judge), refused=len(refused),
                   dropped=sum(len(r["dropped"]) for r in ordered), not_reviewed=not_reviewed,
                   report=str(run_dir / "report.md"), candidates_file=str(run_dir / f"candidates_{first:04d}_{last:04d}.json"))
    write_report(run_dir, ordered, candidates, refused, summary)
    atomic_write_json(run_dir / "summary.json", summary)
    return summary


def build_parser():
    parser = argparse.ArgumentParser(description="Review finished chapters with DeepSeek on Command Code")
    parser.add_argument("--novel", required=True)
    parser.add_argument("--chapters", required=True, help="a chapter or a range such as 11-50")
    parser.add_argument("--budget-usd", type=float, required=True, help="the most this run may spend")
    parser.add_argument("--parallel", type=int, default=150)
    # Low reasoning without the checking request: measured in E26 to catch as much as a high-reasoning review with
    # it (two such reviews agree only about 60% of the time), at about 60% of the cost.
    parser.add_argument("--reasoning", choices=("low", "high"), default="low")
    verify = parser.add_mutually_exclusive_group()
    verify.add_argument("--verify", dest="verify", action="store_true",
                        help="send a second request that checks each chapter's findings (off by default)")
    verify.add_argument("--no-verify", dest="verify", action="store_false", help="the default; kept for old commands")
    parser.set_defaults(verify=False)
    parser.add_argument("--run", help="name of the review folder under output/review (default: the range)")
    parser.add_argument("--provider", default="command_code", help="command_code, opencode_go (bounded "
                        "production provider), or a provider_trial.py provider such as refuseless to test it "
                        "as the reviewer (key from its environment variable)")
    parser.add_argument("--english-dir", help="review English from this folder (relative to the novel) instead of "
                                              "the committed chapters, e.g. output/provider_trials/<run>/chapters")
    parser.add_argument("--repo-root")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    from cli_text_streams import configure_cli_text_streams
    configure_cli_text_streams()
    if args.budget_usd <= 0:
        print("Give the most this review may spend with --budget-usd.")
        return 2
    first, last = parse_range(args.chapters)
    from command_code_provider_credentials import command_code_api_key_scope
    from command_code_provider_transport import create_command_code_client
    from novel_project import load_novel_project
    from production_goat_runtime import GoatBudget
    project = load_novel_project(args.novel, repo_root=args.repo_root)
    # Find and verify per chapter, each possibly sent once more at low reasoning; --budget-usd bounds the cost.
    budget_calls = 4 * (last - first + 1) + 2
    english_dir = (project.root / args.english_dir) if args.english_dir else None
    if args.provider == "opencode_go":
        from opencode_go_provider import create_opencode_go_client, opencode_go_api_key_scope
        from production_provider_contract import PROVIDER_OPENCODE_GO
        with opencode_go_api_key_scope() as key:
            client = create_opencode_go_client(api_key=key)
            try:
                budget = GoatBudget(budget_calls, args.budget_usd, provider=PROVIDER_OPENCODE_GO)
                summary = review_novel(project, client, budget, first=first, last=last, run_name=args.run,
                                       parallel=args.parallel, reasoning=args.reasoning, verify=args.verify,
                                       english_dir=english_dir, provider=PROVIDER_OPENCODE_GO)
            finally:
                client.close()
        summary["provider"] = "opencode_go"
    elif args.provider != "command_code":
        import os
        from openai import OpenAI
        from provider_trial import TRIAL_PROVIDERS, request_headers, trial_session_id
        trial = TRIAL_PROVIDERS.get(args.provider)
        if trial is None:
            print(f"Unknown provider {args.provider!r}; choose command_code, opencode_go, or one of {sorted(TRIAL_PROVIDERS)}.")
            return 2
        key = os.environ.get(trial.key_env, "").strip()
        if not key:
            print(f"Set the {trial.key_env} environment variable to the provider's API key first.")
            return 2
        budget = GoatBudget(budget_calls, args.budget_usd)
        # Same User-Agent and session header as provider_trial.py; one session id per review run.
        review_dir = project.root / "output" / "review" / (args.run or f"{first:04d}_{last:04d}")
        client = OpenAI(api_key=key, base_url=trial.base_url, max_retries=0, timeout=900,
                        default_headers=request_headers(trial, trial_session_id(review_dir)))
        args.parallel = min(args.parallel, trial.max_concurrent)
        summary = review_novel(project, client, budget, first=first, last=last, run_name=args.run,
                               parallel=args.parallel, reasoning=args.reasoning, verify=args.verify,
                               english_dir=english_dir, trial=trial)
        summary["provider"] = trial.name
    else:
        budget = GoatBudget(budget_calls, args.budget_usd)
        with command_code_api_key_scope() as key:
            client = create_command_code_client(api_key=key)
            summary = review_novel(project, client, budget, first=first, last=last, run_name=args.run,
                                   parallel=args.parallel, reasoning=args.reasoning, verify=args.verify,
                                   english_dir=english_dir)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not summary["not_reviewed"] else 1


if __name__ == "__main__":
    sys.exit(main())
