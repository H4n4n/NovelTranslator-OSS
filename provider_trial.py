"""Translate chosen chapters through a trial provider to compare translation quality.

A trial never touches a novel's production state: it reads the source, glossary,
profile and addendum, builds the same translation messages as production
(``build_production_translation_messages``), and writes the English under
``output/provider_trials/<run>/`` only. Progress, pending files, committed
chapters, the glossary and the paid request journal are left alone.

Review a trial with the normal reviewer:
``chapter_review.py --novel X --chapters 1-10 --english-dir output/provider_trials/<run>/chapters``.

Every request says what it is: the User-Agent names NovelTranslator and its version, and a
provider that asks apps for a session header (``session_header``, or ``--session-header``)
gets one id per trial run, kept in ``session.json`` so a resumed run sends the same id.

Safety: each chapter's result is saved as soon as it arrives and a chapter that
already has a result is never sent again. A send whose answer was lost leaves a
``.sent`` marker; the chapter is skipped on later runs unless ``--resend-unanswered``
is given (once). Definite provider errors (429 and 5xx) retry with backoff; a
timeout or dropped connection gets one resend. Every retry is logged in the
chapter record. ``--budget-usd`` bounds the spend, and ``pause.flag`` stops sending.
"""

import argparse
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from noveltranslator_core import atomic_write_json


@dataclass(frozen=True)
class TrialProvider:
    name: str
    base_url: str
    model: str
    key_env: str
    input_usd_per_million: float
    output_usd_per_million: float
    cache_hit_usd_per_million: float
    # Requests the provider accepts at once on the current plan; more get 429s.
    max_concurrent: int
    # Name of the header carrying the run's session id, for providers that ask for one; "" sends none.
    session_header: str = ""
    # Prices multiply by this during DeepSeek's peak UTC windows (Mon-Fri 01:00-04:00, 06:00-10:00).
    peak_multiplier: float = 1.0


def engine_version():
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("noveltranslator")
    except PackageNotFoundError:
        return "dev"


USER_AGENT = f"NovelTranslator/{engine_version()} (provider-trial; batch translation)"


TRIAL_PROVIDERS = {
    "refuseless": TrialProvider(
        name="refuseless",
        base_url="https://api.refuseless.com/v1",
        model="deepseek-v4.1-flash-fast",
        key_env="REFUSELESS_API_KEY",
        input_usd_per_million=0.014,
        output_usd_per_million=0.09,
        cache_hit_usd_per_million=0.002,
        max_concurrent=15,
    ),
    "opencode_go": TrialProvider(
        name="opencode_go",
        base_url="https://opencode.ai/inference/go/openai/v1",
        model="deepseek-v4.1-flash",
        key_env="OPENCODE_GO_API_KEY",
        input_usd_per_million=0.15,
        output_usd_per_million=0.60,
        cache_hit_usd_per_million=0.003,
        max_concurrent=4,
        session_header="x-opencode-session",
        peak_multiplier=2.0,
    ),
}
COMPLETION_TOKENS = 50_000
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_DEFINITE_RETRIES = 3


class TrialError(RuntimeError):
    pass


def peak_price_factor(provider, moment=None):
    """Price multiplier for ``moment``: the provider's peak multiplier in peak hours, else 1.0."""
    if provider.peak_multiplier == 1.0:
        return 1.0
    from noveltranslator_core import is_deepseek_peak_time
    if moment is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return provider.peak_multiplier if is_deepseek_peak_time(moment.astimezone(timezone.utc)) else 1.0


def usage_cost(provider, usage, moment=None):
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    hit = int(usage.get("prompt_cache_hit_tokens") or details.get("cached_tokens") or 0)
    return peak_price_factor(provider, moment) * (
            (prompt - hit) * provider.input_usd_per_million + hit * provider.cache_hit_usd_per_million
            + completion * provider.output_usd_per_million) / 1e6


def worst_case_cost(provider, messages, moment=None):
    # About one token per two characters of prompt is generous for Korean and Chinese.
    prompt = sum(len(m["content"]) for m in messages) // 2 + 1
    return peak_price_factor(provider, moment) * (
            prompt * provider.input_usd_per_million + COMPLETION_TOKENS * provider.output_usd_per_million) / 1e6


def trial_messages(project, profile, system_prompt, chapter, glossary_entries):
    from production_translation_request import build_production_translation_messages
    return build_production_translation_messages(
        chapter, system_prompt=system_prompt, chapter_numbering=project.config.chapter_numbering,
        source_language=project.config.source_language, target_language=project.config.target_language,
        glossary_entries=glossary_entries, profile=profile, continuity_summary="")


def request_body(provider, messages, reasoning_effort):
    # DeepSeek-style providers enforce max_tokens; refuseless ignores max_completion_tokens.
    body = {"model": provider.model, "messages": messages, "max_tokens": COMPLETION_TOKENS}
    if reasoning_effort != "none":
        body["reasoning_effort"] = reasoning_effort
    return body


def _status(exc):
    return getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)


def _is_connection_problem(exc):
    return type(exc).__name__ in ("APIConnectionError", "APITimeoutError", "ConnectionError", "Timeout",
                                  "ReadTimeout", "TimeoutError")


def send_with_retries(send, body, *, sleep=time.sleep):
    """Send one request; returns (response dict, retry log). Raises after the retries run out."""
    retries, resent = [], False
    while True:
        try:
            return send(body), retries
        except Exception as exc:  # noqa: BLE001 - classified below
            status = _status(exc)
            if status in RETRYABLE_STATUS and len(retries) < MAX_DEFINITE_RETRIES:
                retries.append({"kind": "retry", "status": status, "error": str(exc)[:200]})
                sleep(5 * 2 ** (len(retries) - 1))
                continue
            if _is_connection_problem(exc) and not resent:
                resent = True
                retries.append({"kind": "resend_once", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                continue
            raise


class Budget:
    def __init__(self, cap):
        self.cap, self.spent, self.reserved = cap, 0.0, 0.0
        self.lock = threading.Lock()

    def reserve(self, amount):
        with self.lock:
            if self.spent + self.reserved + amount > self.cap:
                return False
            self.reserved += amount
            return True

    def settle(self, reserved, actual):
        with self.lock:
            self.reserved -= reserved
            self.spent += actual


def trial_run_dir(project, run_name):
    return project.root / "output" / "provider_trials" / run_name


def trial_session_id(run_dir):
    """One session id per trial run, kept so that a resumed run keeps sending the same id."""
    path = run_dir / "session.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))["session_id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    session_id = str(uuid.uuid4())
    atomic_write_json(path, {"session_id": session_id, "created_utc": datetime.now(timezone.utc).isoformat()})
    return session_id


def request_headers(provider, session_id, session_header=None):
    headers = {"User-Agent": USER_AGENT}
    name = session_header if session_header is not None else provider.session_header
    if name:
        headers[name] = session_id
    return headers


def run_trial(project, provider, send, *, first, last, cap, run_name, reasoning_effort="low",
              parallel=10, resend_unanswered=False, log=print, sleep=time.sleep, headers=None):
    from translation_profile import effective_translation_instructions, load_translation_profile
    profile = load_translation_profile(project.config.profile, project.repository_root)
    system_prompt = effective_translation_instructions(profile, project.translation_addendum_file)
    glossary = json.loads(project.glossary_file.read_text(encoding="utf-8")).get("entries", {})
    chapters = {c["chapter"]: c for c in json.loads(project.chapters_file.read_text(encoding="utf-8"))}
    run_dir = trial_run_dir(project, run_name)
    out_dir = run_dir / "chapters"
    out_dir.mkdir(parents=True, exist_ok=True)
    budget = Budget(cap)
    pause = project.root / "pause.flag"
    results = {}

    def one(number):
        chapter = chapters.get(number)
        if chapter is None:
            return number, "not in the source"
        record_path, english_path = out_dir / f"{number:04d}.json", out_dir / f"{number:04d}.md"
        sent_marker = out_dir / f"{number:04d}.sent"
        if record_path.is_file() and english_path.is_file():
            return number, "already done"
        if sent_marker.is_file() and not resend_unanswered:
            return number, "sent before with no saved answer; rerun with --resend-unanswered to send it once more"
        if pause.is_file():
            return number, "pause.flag is set"
        messages = trial_messages(project, profile, system_prompt, chapter, glossary)
        body = request_body(provider, messages, reasoning_effort)
        started_at = datetime.now(timezone.utc)
        reserve = worst_case_cost(provider, messages, started_at)
        if not budget.reserve(reserve):
            return number, "budget reached"
        started = started_at.isoformat()
        sent_marker.write_text(started, encoding="utf-8")
        try:
            response, retries = send_with_retries(send, body, sleep=sleep)
        except Exception as exc:  # noqa: BLE001 - reported per chapter, marker kept
            budget.settle(reserve, 0.0)
            return number, f"failed: {type(exc).__name__}: {str(exc)[:200]}"
        usage = response.get("usage") or {}
        cost = usage_cost(provider, usage, started)
        budget.settle(reserve, cost)
        choice = (response.get("choices") or [{}])[0]
        english = ((choice.get("message") or {}).get("content") or "").strip()
        record = {"provider": provider.name, "model": provider.model, "returned_model": response.get("model"),
                  "reasoning_effort": reasoning_effort, "chapter": number, "started_utc": started,
                  "finish_reason": choice.get("finish_reason"), "usage": usage, "cost_usd": round(cost, 6),
                  "retries": retries, "source_characters": len(chapter["text"]), "english_characters": len(english)}
        if english:
            english_path.write_text(english + "\n", encoding="utf-8")
        atomic_write_json(record_path, record)
        sent_marker.unlink(missing_ok=True)
        if not english:
            return number, f"empty answer (finish_reason {choice.get('finish_reason')!r})"
        log(f"Chapter {number}: {len(english):,} characters, ${cost:.4f}"
            + (f", {len(retries)} retry/resend" if retries else ""))
        return number, "translated"

    with ThreadPoolExecutor(max_workers=max(1, min(parallel, provider.max_concurrent))) as pool:
        for number, outcome in pool.map(one, range(first, last + 1)):
            results[number] = outcome
    summary = {"novel": project.config.id, "provider": provider.name, "model": provider.model, "run": run_name,
               "chapters": f"{first}-{last}", "spent_usd": round(budget.spent, 6), "request_headers": headers or {},
               "translated": sorted(n for n, o in results.items() if o == "translated"),
               "not_translated": {n: o for n, o in results.items() if o not in ("translated", "already done")},
               "english_dir": str(out_dir)}
    atomic_write_json(run_dir / f"summary_{first:04d}_{last:04d}.json", summary)
    return summary


def openai_sender(provider, api_key, headers):
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=provider.base_url, max_retries=0, timeout=600,
                    default_headers=headers)

    def send(body):
        extra = {k: v for k, v in body.items() if k == "reasoning_effort"}
        rest = {k: v for k, v in body.items() if k != "reasoning_effort"}
        return client.chat.completions.create(**rest, extra_body=extra or None).model_dump()
    return send


def parse_range(text):
    first, _, last = text.partition("-")
    return int(first), int(last or first)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Translate chapters through a trial provider (no production state)")
    parser.add_argument("--novel", required=True)
    parser.add_argument("--provider", required=True, choices=sorted(TRIAL_PROVIDERS))
    parser.add_argument("--chapters", required=True, help="a chapter or a range such as 1-10")
    parser.add_argument("--budget-usd", type=float, required=True)
    parser.add_argument("--run", help="folder under output/provider_trials (default: the provider name)")
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high", "none"), default="low")
    parser.add_argument("--parallel", type=int, default=15,
                        help="requests at once (never more than the provider's max_concurrent)")
    parser.add_argument("--resend-unanswered", action="store_true")
    parser.add_argument("--session-header", help="send the run's session id in this header "
                        "(overrides the provider's own setting; give an empty string to send none)")
    parser.add_argument("--repo-root")
    args = parser.parse_args(argv)
    from cli_text_streams import configure_cli_text_streams
    from novel_project import load_novel_project
    configure_cli_text_streams()
    if args.budget_usd <= 0:
        print("Give the most this trial may spend with --budget-usd.")
        return 2
    provider = TRIAL_PROVIDERS[args.provider]
    key = os.environ.get(provider.key_env, "").strip()
    if not key:
        print(f"Set the {provider.key_env} environment variable to the provider's API key first.")
        return 2
    project = load_novel_project(args.novel, repo_root=args.repo_root)
    first, last = parse_range(args.chapters)
    run_name = args.run or provider.name
    headers = request_headers(provider, trial_session_id(trial_run_dir(project, run_name)), args.session_header)
    summary = run_trial(project, provider, openai_sender(provider, key, headers), first=first, last=last,
                        cap=args.budget_usd, run_name=run_name,
                        reasoning_effort=args.reasoning_effort, parallel=args.parallel,
                        resend_unanswered=args.resend_unanswered, headers=headers)
    print(json.dumps(summary, indent=2, ensure_ascii=False).replace(key, "[redacted]"))
    return 0 if not summary["not_translated"] else 1


if __name__ == "__main__":
    sys.exit(main())
