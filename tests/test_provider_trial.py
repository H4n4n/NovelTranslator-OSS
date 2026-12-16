"""Provider trials: production prompt, own output folder, no production state, bounded spend."""
import json
import socket
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

import provider_trial

SOURCES = {1: "1화\n\n“검을 들어라.”\n\n백운검이 빛났다.", 2: "2화\n\n그는 웃었다."}


@pytest.fixture(autouse=True)
def zero_network(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network forbidden"))


def project(tmp_path):
    from novel_project import repository_root
    root = tmp_path / "novel"
    (root / "data").mkdir(parents=True)
    (root / "data" / "chapters.json").write_text(json.dumps(
        [{"chapter": n, "text": t, "heading": f"{n}화", "unit_kind": "chapter", "local_chapter_number": n,
          "local_chapter_start": n, "local_chapter_end": n, "volume_index": 1}
         for n, t in SOURCES.items()], ensure_ascii=False), encoding="utf-8")
    (root / "data" / "glossary.json").write_text(json.dumps(
        {"entries": {"백운검": {"english": "White Cloud Sword", "category": "artifact", "status": "locked"}}},
        ensure_ascii=False), encoding="utf-8")
    (root / "translation_addendum.txt").write_text("Keep the source's paragraphs.", encoding="utf-8")
    return NS(root=root, repository_root=repository_root(), chapters_file=root / "data" / "chapters.json",
              glossary_file=root / "data" / "glossary.json", translation_addendum_file=root / "translation_addendum.txt",
              config=NS(id="synthetic", profile="korean_modern", chapter_numbering="spine_sequential",
                        source_language="ko", target_language="en"))


class FakeSend:
    def __init__(self, failures=()):
        self.bodies, self.failures = [], list(failures)

    def __call__(self, body):
        self.bodies.append(body)
        if self.failures:
            raise self.failures.pop(0)
        return {"model": "deepseek-v4.1-flash-fast", "choices": [{"finish_reason": "stop", "message": {
            "content": "Chapter 1\n\nThe White Cloud Sword shone."}}],
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}}


def run(tmp_path, send, novel=None, **options):
    novel = novel or project(tmp_path)
    options.setdefault("cap", 1.0)
    summary = provider_trial.run_trial(novel, provider_trial.TRIAL_PROVIDERS["refuseless"], send, first=1, last=2,
                                       run_name="t", log=lambda *_: None, sleep=lambda *_: None, **options)
    return novel, summary


def test_trial_uses_the_production_messages_and_writes_only_its_own_folder(tmp_path):
    send = FakeSend()
    novel, summary = run(tmp_path, send)
    assert summary["translated"] == [1, 2] and summary["not_translated"] == {}
    body = next(b for b in send.bodies if "백운검" in b["messages"][1]["content"])
    assert body["model"] == "deepseek-v4.1-flash-fast" and body["reasoning_effort"] == "low"
    assert body["max_tokens"] == provider_trial.COMPLETION_TOKENS and "max_completion_tokens" not in body
    assert "White Cloud Sword" in body["messages"][1]["content"] and "Keep the source's paragraphs." in body["messages"][0]["content"]
    # 1M input at $0.014 plus 1M output at $0.09, twice.
    assert summary["spent_usd"] == pytest.approx(2 * 0.104)
    out = novel.root / "output" / "provider_trials" / "t" / "chapters"
    assert sorted(p.name for p in out.iterdir()) == ["0001.json", "0001.md", "0002.json", "0002.md"]
    assert sorted(p.name for p in (novel.root / "data").iterdir()) == ["chapters.json", "glossary.json"]
    assert not (novel.root / "output" / "chapters").exists()


def test_a_rerun_sends_nothing_and_a_lost_answer_is_not_resent_without_asking(tmp_path):
    novel, _ = run(tmp_path, FakeSend())
    again = FakeSend()
    run(tmp_path, again, novel=novel)
    assert again.bodies == []
    (novel.root / "output" / "provider_trials" / "t" / "chapters" / "0002.md").unlink()
    (novel.root / "output" / "provider_trials" / "t" / "chapters" / "0002.json").unlink()
    (novel.root / "output" / "provider_trials" / "t" / "chapters" / "0002.sent").write_text("x")
    third = FakeSend()
    _, summary = run(tmp_path, third, novel=novel)
    assert third.bodies == [] and "resend-unanswered" in summary["not_translated"][2]
    _, summary = run(tmp_path, third, novel=novel, resend_unanswered=True)
    assert len(third.bodies) == 1 and summary["translated"] == [2]


def test_budget_and_pause_stop_sending(tmp_path):
    send = FakeSend()
    _, summary = run(tmp_path, send, cap=0.001)
    assert send.bodies == [] and set(summary["not_translated"].values()) == {"budget reached"}
    novel = project(tmp_path / "b")
    (novel.root / "pause.flag").write_text("")
    _, summary = run(tmp_path, send, novel=novel)
    assert send.bodies == [] and set(summary["not_translated"].values()) == {"pause.flag is set"}


def test_definite_errors_retry_and_a_dropped_connection_is_resent_once(tmp_path):
    busy = type("RateLimit", (Exception,), {"status_code": 429})
    dropped = type("APIConnectionError", (Exception,), {})
    send = FakeSend(failures=[busy(), dropped()])
    novel, summary = run(tmp_path, send, parallel=1)
    record = json.loads((novel.root / "output" / "provider_trials" / "t" / "chapters" / "0001.json").read_text())
    assert [r["kind"] for r in record["retries"]] == ["retry", "resend_once"] and summary["translated"] == [1, 2]
    send = FakeSend(failures=[dropped(), dropped()])
    _, summary = run(tmp_path / "c", send, novel=project(tmp_path / "c"), parallel=1)
    assert summary["not_translated"][1].startswith("failed: APIConnectionError")


def test_requests_at_once_never_exceed_the_providers_limit(tmp_path, monkeypatch):
    import threading
    seen, lock, active = [], threading.Lock(), [0]

    class Counting(FakeSend):
        def __call__(self, body):
            with lock:
                active[0] += 1
                seen.append(active[0])
            try:
                import time
                time.sleep(0.01)
                return super().__call__(body)
            finally:
                with lock:
                    active[0] -= 1
    limited = provider_trial.TrialProvider(**{**provider_trial.TRIAL_PROVIDERS["refuseless"].__dict__,
                                              "max_concurrent": 1})
    novel = project(tmp_path)
    provider_trial.run_trial(novel, limited, Counting(), first=1, last=2, cap=1.0, run_name="t", parallel=50,
                             log=lambda *_: None, sleep=lambda *_: None)
    assert max(seen) == 1


def test_requests_name_the_engine_and_a_resumed_run_keeps_its_session_id(tmp_path):
    from dataclasses import replace
    run_dir = tmp_path / "run"
    first = provider_trial.trial_session_id(run_dir)
    assert provider_trial.trial_session_id(run_dir) == first
    assert provider_trial.trial_session_id(tmp_path / "other") != first
    provider = provider_trial.TRIAL_PROVIDERS["refuseless"]
    headers = provider_trial.request_headers(provider, first)
    assert headers == {"User-Agent": provider_trial.USER_AGENT}
    assert provider_trial.USER_AGENT.startswith("NovelTranslator/")
    asking = replace(provider, session_header="x-opencode-session")
    assert provider_trial.request_headers(asking, first)["x-opencode-session"] == first
    assert "x-opencode-session" not in provider_trial.request_headers(asking, first, session_header="")
    assert provider_trial.request_headers(provider, first, session_header="x-session")["x-session"] == first


def test_opencode_go_is_a_trial_provider_with_a_session_header_and_peak_prices():
    provider = provider_trial.TRIAL_PROVIDERS["opencode_go"]
    assert provider.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert provider.model == "deepseek-v4.1-flash" and provider.key_env == "OPENCODE_GO_API_KEY"
    assert (provider.input_usd_per_million, provider.output_usd_per_million, provider.cache_hit_usd_per_million) == (
        0.15, 0.60, 0.003)
    assert provider.max_concurrent == 4 and provider.peak_multiplier == 2.0
    assert provider_trial.request_headers(provider, "synthetic-session") == {
        "User-Agent": provider_trial.USER_AGENT, "x-opencode-session": "synthetic-session"}
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000,
             "prompt_tokens_details": {"cached_tokens": 0}}
    off_peak = 0.15 + 0.60
    monday_peak = datetime(2026, 11, 9, 2, tzinfo=timezone.utc)      # Monday 02:00 UTC
    monday_flat = datetime(2026, 11, 9, 5, tzinfo=timezone.utc)      # Monday between windows
    saturday_peak_hour = datetime(2026, 11, 14, 2, tzinfo=timezone.utc)  # Saturday 02:00 UTC
    assert provider_trial.usage_cost(provider, usage, monday_peak) == pytest.approx(2 * off_peak)
    assert provider_trial.usage_cost(provider, usage, monday_flat) == pytest.approx(off_peak)
    assert provider_trial.usage_cost(provider, usage, saturday_peak_hour) == pytest.approx(off_peak)
    assert provider_trial.usage_cost(provider, usage, monday_peak.isoformat()) == pytest.approx(2 * off_peak)
    messages = [{"role": "user", "content": "x" * 200}]
    assert provider_trial.worst_case_cost(provider, messages, monday_peak) == pytest.approx(
        2 * provider_trial.worst_case_cost(provider, messages, monday_flat))


def test_the_sender_puts_the_headers_on_every_request():
    from openai._models import FinalRequestOptions
    provider = provider_trial.TRIAL_PROVIDERS["refuseless"]
    headers = {"User-Agent": provider_trial.USER_AGENT, "x-opencode-session": "synthetic-session"}
    send = provider_trial.openai_sender(provider, "synthetic-key", headers)
    client = next(c.cell_contents for c in send.__closure__ if hasattr(c.cell_contents, "_build_request"))
    request = client._build_request(FinalRequestOptions.construct(method="post", url="/chat/completions", json_data={}))
    assert request.headers["user-agent"] == provider_trial.USER_AGENT
    assert request.headers["x-opencode-session"] == "synthetic-session"
