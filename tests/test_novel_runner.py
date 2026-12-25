"""One start command, using the real lifecycle with fake credentials and transport."""
import json

import httpx
import openai
import pytest

import glossary_checks
import novel_runner
import provider_retry_policy
import review_queue
import translate
import command_code_provider_transport as transport
from test_goat_unattended import fake_runtime, novel

pytestmark = pytest.mark.usefixtures("synthetic_goat_hard_bound")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(provider_retry_policy.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(novel_runner.time, "sleep", lambda seconds: None)


def progress(project):
    return json.loads(project.progress_file.read_text(encoding="utf-8"))


def wrap_create(monkeypatch, behavior):
    """Run behavior(call_number) before each fake send; it may raise."""
    real_factory = transport.create_command_code_client
    calls = []

    def factory(**kwargs):
        client = real_factory(**kwargs)
        real_create = client.chat.completions.create

        def create(**wire):
            calls.append(wire)
            behavior(len(calls))
            return real_create(**wire)
        client.chat.completions.create = create
        return client
    monkeypatch.setattr(transport, "create_command_code_client", factory)
    return calls


def status_error(status, message="error"):
    request = httpx.Request("POST", "https://example.test")
    return openai.APIStatusError(message, response=httpx.Response(status, request=request), body={"message": message})


def test_start_runs_whole_novel_with_one_command(tmp_path, monkeypatch, capsys):
    project = novel(tmp_path)
    fake_runtime(project, monkeypatch, tmp_path)
    code = translate.main(["--novel", "fixture", "--repo-root", str(tmp_path), "--start", "--budget-usd", "10"])
    output = capsys.readouterr().out
    result = json.loads(output[output.rfind('\n{\n  "status"') + 1:])
    assert code == 0 and result["status"] == novel_runner.COMPLETE, result
    assert progress(project)["last_completed"] == 26
    assert json.loads((project.data_dir / "last_run.json").read_text(encoding="utf-8"))["status"] == novel_runner.COMPLETE


def test_first_start_saves_startup_glossary_cleanup(tmp_path, monkeypatch, capsys):
    """No chapter is committed yet, so the cleanup only saves the glossary."""
    project = novel(tmp_path)
    glossary = json.loads(project.glossary_file.read_text(encoding="utf-8"))
    glossary["entries"]["傳音"] = dict(english="voice transmission", category="technique",
        status="provisional", first_chapter=1)
    project.glossary_file.write_text(json.dumps(glossary, ensure_ascii=False), encoding="utf-8")
    fake_runtime(project, monkeypatch, tmp_path)
    code = translate.main(["--novel", "fixture", "--repo-root", str(tmp_path), "--start", "--budget-usd", "10"])
    output = capsys.readouterr().out
    result = json.loads(output[output.rfind('\n{\n  "status"') + 1:])
    assert code == 0 and result["status"] == novel_runner.COMPLETE, result
    assert output.count("STARTUP GLOSSARY CLEANUP") == 1
    entries = json.loads(project.glossary_file.read_text(encoding="utf-8"))["entries"]
    assert entries["傳音"]["english"] == "Voice Transmission"


def test_startup_stop_reports_its_cause(tmp_path, monkeypatch):
    from production_failure_classification import ProductionIntegrityError
    project = novel(tmp_path, count=3)

    def fail(*args):
        raise ProductionIntegrityError("AUT2: STARTUP_TEST_REASON")

    def hook(module):
        module.apply_known_glossary_fixes = fail
    fake_runtime(project, monkeypatch, tmp_path, load_hook=hook)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.STOPPED and result["reason"] == "unexpected_stop", result
    assert "ProductionIntegrityError during startup (AUT2: STARTUP_TEST_REASON)" in result["message"], result
    saved = json.loads((project.data_dir / "last_run.json").read_text(encoding="utf-8"))
    assert saved["message"] == result["message"]
    assert novel_runner.last_logged_error(project)["stage"] == "startup"


def test_no_budget_stops_with_plain_message(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path)
    assert result["status"] == novel_runner.STOPPED and result["reason"] == "no_budget"


def test_budget_too_small_stops_cleanly(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    _, sends, _, _ = fake_runtime(project, monkeypatch, tmp_path)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=0.001)
    assert result["status"] == novel_runner.BUDGET_REACHED
    assert progress(project)["last_completed"] == 0 and sends == []


def test_budget_persists_across_runs(tmp_path, monkeypatch):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    first = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert first["status"] == novel_runner.COMPLETE, first
    second = novel_runner.run_novel("fixture", repo_root=tmp_path)
    assert second["status"] == novel_runner.COMPLETE, second


def test_finished_book_is_complete_with_its_budget_used_up(tmp_path, monkeypatch):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    assert novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)["status"] == novel_runner.COMPLETE
    budget = json.loads(novel_runner.budget_path(project).read_text(encoding="utf-8"))
    novel_runner.budget_path(project).write_text(json.dumps({**budget, "limit_usd": -1}), encoding="utf-8")
    assert novel_runner.run_novel("fixture", repo_root=tmp_path)["status"] == novel_runner.COMPLETE


def test_record_if_complete_replaces_an_earlier_stop_only_when_finished(tmp_path, monkeypatch):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    path = project.data_dir / "last_run.json"
    stopped = {"status": novel_runner.STOPPED, "reader_epub": "BUILT", "message": "The run stopped."}
    path.write_text(json.dumps(stopped), encoding="utf-8")
    assert novel_runner.record_if_complete(project) is None  # Nothing translated yet.
    assert json.loads(path.read_text(encoding="utf-8")) == stopped
    assert novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)["status"] == novel_runner.COMPLETE
    path.write_text(json.dumps(stopped), encoding="utf-8")
    result = novel_runner.record_if_complete(project)
    assert result["status"] == novel_runner.COMPLETE and result["reader_epub"] == "BUILT"
    assert json.loads(path.read_text(encoding="utf-8")) == result


def test_requests_in_an_unfinished_audit_count_against_the_budget(tmp_path):
    project = novel(tmp_path, count=2)
    novel_runner.set_budget(project, 1.0)
    audits = project.root / "output" / "audits"
    audits.mkdir(parents=True, exist_ok=True)
    (audits / "audit_0001_0002.checkpoint.json").write_text(json.dumps(
        {"attempt_records": [{"stats": {"rate_correct_cost_usd": 0.25}}, {"stats": {"rate_correct_cost_usd": 0.15}}, {}]}), encoding="utf-8")
    assert novel_runner.remaining_budget(project) == pytest.approx(0.6)
    novel_runner.set_budget(project, 1.0)
    assert novel_runner.remaining_budget(project) == pytest.approx(1.0)


def test_transient_errors_do_not_stop_the_run(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)

    def flaky(call):
        if call in {1, 4}:
            raise status_error(503)
    wrap_create(monkeypatch, flaky)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.COMPLETE, result
    assert progress(project)["last_completed"] == 3


def test_interrupted_request_resends_once_and_finishes(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)

    def crash(call):
        if call == 2:
            raise KeyboardInterrupt
    wrap_create(monkeypatch, crash)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.COMPLETE, result
    assert (project.data_dir / "provider_resends.jsonl").is_file()
    translations = [path for path in (project.data_dir / "provider_request_journal").glob("*chapter_translation.json")]
    assert len(translations) == 3


def test_bad_key_stops_with_actionable_message(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)

    def rejected(call):
        raise status_error(401)
    wrap_create(monkeypatch, rejected)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.STOPPED, result
    assert result["reason"] == "provider_key_or_credit" and "API key" in result["message"], result
    assert progress(project)["last_completed"] == 0
    journal = json.loads(next((project.data_dir / "provider_request_journal").glob("*.json")).read_text(encoding="utf-8"))
    assert journal["status"] == "planned"


def test_stop_message_ignores_errors_from_earlier_runs(tmp_path):
    from datetime import datetime, timedelta, timezone
    project = novel(tmp_path, count=3)
    project.logs_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    old = {"timestamp_utc": (now - timedelta(days=1)).isoformat(), "event": "error",
           "error_type": "GoatProviderStop", "error_message": "provider_key_or_credit", "stage": "translation"}
    log = project.logs_dir / "run_earlier.jsonl"
    log.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert novel_runner.describe_stop(project)["reason"] == "provider_key_or_credit"
    stale = novel_runner.describe_stop(project, since=now)
    assert stale["reason"] == "unexpected_stop" and "no error was logged" in stale["message"], stale
    fresh = dict(old, timestamp_utc=(now + timedelta(seconds=1)).isoformat())
    log.write_text(json.dumps(old) + "\n" + json.dumps(fresh) + "\n", encoding="utf-8")
    assert novel_runner.describe_stop(project, since=now)["reason"] == "provider_key_or_credit"


def test_pause_flag_returns_paused(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)
    project.pause_file.write_text("", encoding="utf-8")
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.PAUSED


def test_second_ambiguous_failure_blocks_with_message(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    fake_runtime(project, monkeypatch, tmp_path)

    network_is_bad = [True]

    def cut_off(call):
        if network_is_bad:
            raise KeyboardInterrupt
    wrap_create(monkeypatch, cut_off)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.STOPPED
    assert result["reason"] == "ambiguous_request_blocked"
    assert novel_runner.run_novel("fixture", repo_root=tmp_path)["reason"] == "ambiguous_request_blocked"

    assert novel_runner.allow_resend(project)
    assert novel_runner.allow_resend(project) == []
    network_is_bad.clear()
    assert novel_runner.run_novel("fixture", repo_root=tmp_path)["status"] == novel_runner.COMPLETE


def refuse_translations(monkeypatch, *, times):
    """The provider's filter refuses the first translation sends, at no cost."""
    real_factory = transport.create_command_code_client
    wires = []

    def factory(**kwargs):
        client = real_factory(**kwargs)
        real_create = client.chat.completions.create

        def create(**wire):
            response = real_create(**wire)
            if wire.get("max_completion_tokens") == 50000:
                wires.append(wire)
                if len(wires) <= times:
                    response.choices[0].finish_reason = "content_filter"
                    response.choices[0].message.content = "refused"
                    response.usage.prompt_tokens = response.usage.completion_tokens = response.usage.total_tokens = 0
            return response
        client.chat.completions.create = create
        return client
    monkeypatch.setattr(transport, "create_command_code_client", factory)
    return wires


def test_a_filtered_chapter_is_sent_again_with_context_in_the_system_message(tmp_path, monkeypatch):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    wires = refuse_translations(monkeypatch, times=1)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.COMPLETE, result
    assert "ESTABLISHED GLOSSARY" in wires[0]["messages"][-1]["content"]
    assert "ESTABLISHED GLOSSARY" in wires[1]["messages"][0]["content"]
    assert "ESTABLISHED GLOSSARY" not in wires[1]["messages"][-1]["content"]
    assert (project.data_dir / "filter_refused" / "0001.refused_request.json").is_file()
    assert [item["kind"] for item in review_queue.read_items(project.data_dir) if item["chapter"] == 1] == ["filter_retry"]


def test_a_chapter_filtered_twice_stops_with_a_plain_message(tmp_path, monkeypatch):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    refuse_translations(monkeypatch, times=2)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.STOPPED and result["reason"] == "provider_refused", result
    assert progress(project)["last_completed"] == 0


def test_crash_after_paid_translation_replays_without_resending(tmp_path, monkeypatch):
    project = novel(tmp_path, count=3)
    failed = []

    def fail_once(module):
        real = module.save_json

        def save_json(path, value):
            if str(path).endswith("0002.json") and "pending" in str(path) and not failed:
                failed.append(path)
                raise OSError("disk hiccup")
            return real(path, value)
        module.save_json = save_json
    _, _, operations, _ = fake_runtime(project, monkeypatch, tmp_path, load_hook=fail_once)
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert failed and result["status"] == novel_runner.COMPLETE, result
    assert [n for n, kind in operations if kind == "chapter_translation"] == [1, 2, 3]



def test_serious_items_list_only_open_cut_off_and_commit_flags(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    review_queue.add_item(data, chapter=7, kind="possible_missing_dialogue", detail="1 fewer line")
    review_queue.add_item(data, chapter=35, kind="possible_cut_off", detail="The English is 15% of the usual length")
    review_queue.add_item(data, chapter=12, kind="commit_qa", detail="Translation suspiciously short")
    review_queue.add_item(data, chapter=12, kind="flag_resolved", detail="commit_qa")
    assert review_queue.serious_items(data) == [
        {"chapter": 35, "kind": "possible_cut_off", "detail": "The English is 15% of the usual length"}]


def test_a_run_lists_chapters_that_may_have_lost_text(tmp_path, monkeypatch, capsys):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    review_queue.add_item(project.data_dir, chapter=2, kind="possible_cut_off", detail="may be cut off")
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["needs_attention"] == [{"chapter": 2, "kind": "possible_cut_off", "detail": "may be cut off"}]
    assert json.loads((project.data_dir / "last_run.json").read_text(encoding="utf-8"))["needs_attention"]
    assert "Chapter 2 (possible_cut_off)" in capsys.readouterr().out
    assert novel_runner.record_if_complete(project)["needs_attention"][0]["chapter"] == 2


def test_a_run_lists_glossary_entries_that_differ_from_the_novels_rules(tmp_path, monkeypatch, capsys):
    project = novel(tmp_path, count=2)
    fake_runtime(project, monkeypatch, tmp_path)
    row = {"korean": "오빠", "english": "older brother", "status": "locked", "category": "title",
           "rules_english": ["oppa"], "rule": "오빠 \"oppa\""}
    monkeypatch.setattr(glossary_checks, "rule_conflicts", lambda project: [row])
    result = novel_runner.run_novel("fixture", repo_root=tmp_path, budget_usd=10)
    assert result["status"] == novel_runner.COMPLETE
    assert result["rule_conflicts"] == [{"korean": "오빠", "english": "older brother", "status": "locked",
                                         "rules_english": ["oppa"]}]
    assert json.loads((project.data_dir / "last_run.json").read_text(encoding="utf-8"))["rule_conflicts"]
    assert capsys.readouterr().out.count("오빠 = older brother (locked); rules: oppa") >= 1
