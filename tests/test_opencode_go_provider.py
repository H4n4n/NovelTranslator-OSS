"""Zero-network tests for OpenCode Go as a bounded production provider."""
import json
import socket
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

import noveltranslator_core as core
import production_provider_contract as contract
import production_provider_runtime as provider_runtime
import opencode_go_provider as opencode
import run_production_engine as launcher
from production_goat_runtime import GoatBudget, install_goat_runtime
from controlled_trial_plan import build_controlled_trial_plan
from test_controlled_trial_plan import _empty_project, _write_json

PROVIDER = contract.PROVIDER_OPENCODE_GO
CLOCK = lambda: datetime(2026, 10, 5, 2, tzinfo=timezone.utc)  # Monday 02:00 UTC, peak.
OFF_PEAK = lambda: datetime(2026, 10, 5, 5, tzinfo=timezone.utc)
IDENTITY = provider_runtime.provider_identity(PROVIDER, "v41-flash")


@pytest.fixture(autouse=True)
def zero_network(monkeypatch):
    monkeypatch.delenv(provider_runtime.PROVIDER_ENV, raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network forbidden"))


def test_opencode_go_backend_contract_identity():
    backend = contract.resolve_provider_backend(
        contract.PROVIDER_OPENCODE_GO, wire_model=contract.OPENCODE_GO_DEEPSEEK_V41_FLASH)
    assert backend.provider == "opencode_go"
    assert backend.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert backend.chat_completions_url() == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert backend.wire_model == "deepseek-v4.1-flash"
    assert backend.credential_source == "opencode_go_env"
    assert backend.reasoning_effort == "low"
    assert backend.translation_completion_tokens == 50000
    assert backend.auxiliary_completion_tokens is None
    assert backend.identity()["auxiliary_completion_policy"] == "provider_unbounded"
    assert backend.accounting == "opencode_go_plan_allowance"
    assert backend.pricing_unit == "usd_go_allowance_per_1m_tokens"
    with pytest.raises(contract.ProviderBackendError):
        contract.resolve_provider_backend(PROVIDER, wire_model="deepseek/deepseek-v4.1-flash")


def test_opencode_go_provider_identity_is_distinct_and_requires_v41_flash():
    goat = provider_runtime.provider_identity(contract.PROVIDER_COMMAND_CODE, "v41-flash")
    assert IDENTITY["provider"] == "opencode_go"
    assert IDENTITY["base_url"] == "https://opencode.ai/inference/go/openai/v1"
    assert IDENTITY["wire_model"] == "deepseek-v4.1-flash"
    assert IDENTITY["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    assert IDENTITY["logical_model"] == "deepseek-flash"
    assert IDENTITY["translation_completion_tokens"] == 50000
    assert IDENTITY["scheduler_mode"] == "provider_unrestricted"
    assert IDENTITY["provider_invoice_claimed"] is False
    assert IDENTITY["auxiliary_completion_policy"] == "provider_unbounded"
    assert IDENTITY["reasoning_by_operation"]["translation"] == "low"
    assert IDENTITY != goat
    assert IDENTITY["accounting_policy_sha256"] != goat["accounting_policy_sha256"]
    with pytest.raises(ValueError):
        provider_runtime.provider_identity(PROVIDER, "pro")


def test_opencode_go_request_identity_and_pricing_snapshot():
    wire = opencode.build_opencode_go_request(
        messages=[{"role": "user", "content": "source"}], max_output_tokens=50000)
    assert wire["model"] == "deepseek-v4.1-flash"
    assert wire["reasoning_effort"] == "low"
    assert wire["max_completion_tokens"] == 50000
    identity = opencode.build_opencode_go_request_identity(request_body=wire)
    assert identity.provider == "opencode_go"
    assert identity.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert identity.requested_model == "deepseek-v4.1-flash"
    assert len(identity.request_sha256) == 64
    with pytest.raises(ValueError):
        opencode.build_opencode_go_request_identity(request_body=wire, base_url="https://api.deepseek.com")
    peak = opencode.opencode_go_pricing_snapshot(CLOCK().isoformat())
    flat = opencode.opencode_go_pricing_snapshot(OFF_PEAK().isoformat())
    assert peak["pricing_period"] == "peak" and flat["pricing_period"] == "off_peak"
    assert peak["output_rate_per_million"] == 2 * flat["output_rate_per_million"]
    assert peak["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    assert flat["cache_hit_rate_per_million"] == 0.003


def test_opencode_go_accounting_and_usage_limit_wait_semantics():
    usage = NS(prompt_tokens=1000, completion_tokens=500, total_tokens=1500,
               cached_tokens=200, cached_tokens_exposed=True,
               reasoning_tokens=None, reasoning_tokens_exposed=False)
    peak = opencode.account_opencode_go_usage("deepseek-v4.1-flash", usage, CLOCK().isoformat())
    flat = opencode.account_opencode_go_usage("deepseek-v4.1-flash", usage, OFF_PEAK().isoformat())
    assert peak["cost_usd"] == pytest.approx(2 * flat["cost_usd"])
    assert peak["pricing_period"] == "peak" and flat["pricing_period"] == "off_peak"
    assert peak["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    from production_accounting import OPENCODE_GO_METADATA, validate_goat_stats
    stats = {**flat, **OPENCODE_GO_METADATA}
    validate_goat_stats(stats)
    with pytest.raises(ValueError):
        opencode.account_opencode_go_usage("deepseek/deepseek-v4.1-flash", usage, CLOCK().isoformat())


def test_opencode_go_client_identity_user_agent_and_session_header():
    from openai._models import FinalRequestOptions
    client = opencode.create_opencode_go_client(api_key="fake")
    assert str(client.base_url) == "https://opencode.ai/inference/go/openai/v1/"
    request = client._build_request(FinalRequestOptions.construct(
        method="post", url="/chat/completions", json_data={},
        headers={"x-opencode-session": "ses_" + "0" * 32}))
    assert request.headers["user-agent"].startswith("NovelTranslator/")
    assert request.headers["x-opencode-session"] == "ses_" + "0" * 32
    assert opencode.opencode_go_session_id("fixture", 1).startswith("ses_")
    assert opencode.opencode_go_session_id("fixture", 1) == opencode.opencode_go_session_id("fixture", 1)
    assert opencode.opencode_go_session_id("fixture", 1) != opencode.opencode_go_session_id("fixture", 2)
    client.close()


def response(*, model=None, usage=True, content="English translation.", finish="stop", completion=10, reasoning=None):
    return NS(id="fake-response", model=model or IDENTITY["wire_model"],
        choices=[NS(finish_reason=finish, message=NS(content=content))],
        usage=NS(prompt_tokens=20, completion_tokens=completion, total_tokens=20 + completion,
            completion_tokens_details=NS(reasoning_tokens=reasoning) if reasoning is not None else None,
            prompt_tokens_details=NS(cached_tokens=3)) if usage else None)


def kwargs(ceiling=12000):
    return {"model": "deepseek-flash", "messages": [{"role": "user", "content": "source"}],
            "max_tokens": ceiling, "extra_body": {"thinking": {"type": "disabled"}}}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    project = _empty_project(tmp_path)
    before = launcher._capture_core_runtime() if hasattr(launcher, "_capture_core_runtime") else None
    from controlled_trial_execute import _capture_core_runtime, _restore_core_runtime
    before = _capture_core_runtime()
    monkeypatch.chdir(project.root)
    prepared = launcher.prepare_production_runtime("v41-flash", project.pending_dir, provider_selection=PROVIDER)
    module = launcher.load_production_module()
    monkeypatch.setattr(module, "load_dotenv", lambda: pytest.fail("dotenv forbidden"))
    monkeypatch.setattr(module, "OpenAI", lambda *a, **k: pytest.fail("direct client forbidden"))
    module.initialize_production_runtime_state(activate_provider=False, provider_backend=PROVIDER)
    sends, headers = [], []

    def create(**body):
        extra = body.pop("extra_headers", None)
        headers.append(extra)
        sends.append(body)
        return response()
    client = NS(chat=NS(completions=NS(create=create)))
    budget = GoatBudget(8, 1.0, provider=PROVIDER)
    runtime = install_goat_runtime(module, provider_client=client, budget=budget, clock=CLOCK, provider=PROVIDER)
    yield project, module, sends, headers, client, budget, prepared, runtime
    _restore_core_runtime(before)


def test_opencode_runtime_normalizes_sends_identifies_and_replays_without_resending(engine):
    project, module, sends, headers, client, budget, prepared, runtime = engine
    assert prepared["provider_identity"] == IDENTITY
    first = module.journaled_chat_request("chapter_translation", 1, "甲", kwargs())
    second = module.journaled_chat_request("chapter_translation", 1, "甲", kwargs())
    assert len(sends) == 1 and first["api_called"] and second["replayed"]
    assert first["response"] == second["response"]
    wire = sends[0]
    assert wire["model"] == "deepseek-v4.1-flash"
    assert wire["reasoning_effort"] == "low"
    assert wire["max_completion_tokens"] == 50000
    assert "max_tokens" not in wire and "extra_body" not in wire
    assert headers == [{"x-opencode-session": opencode.opencode_go_session_id("fixture", 1)}]
    journal = json.loads((project.data_dir / "provider_request_journal" /
                          "0001.chapter_translation.json").read_text(encoding="utf-8"))
    assert journal["provider"] == "opencode_go"
    assert journal["model"] == "deepseek-v4.1-flash"
    assert journal["provider_policy"] == IDENTITY
    stats = first["response"]["stats"]
    assert stats["provider"] == "opencode_go"
    assert stats["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    assert stats["pricing_unit"] == "usd_go_allowance_per_1m_tokens"
    assert stats["accounting"] == "opencode_go_plan_allowance"
    assert stats["request_started_utc"] == CLOCK().isoformat()
    assert stats["cost_usd"] == pytest.approx(
        ((20 - 3) * 0.30 + 3 * 0.006 + 10 * 1.20) / 1_000_000)
    assert budget.actual_cost_usd == stats["cost_usd"]
    # Accounting helpers adopt zero legacy state and accept the opencode metadata.
    from production_accounting import bind_progress_accounting, validate_progress_accounting
    validate_progress_accounting(module.progress, expected_provider=PROVIDER)
    bind_progress_accounting(module.progress, stats)
    assert module.progress["provider"] == "opencode_go"
    assert module.progress["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    module.progress.update(total_prompt_tokens=20, total_completion_tokens=10,
        total_cache_hit_tokens=3, total_cache_miss_tokens=17,
        estimated_cost_usd=stats["cost_usd"], rate_correct_cost_usd=stats["cost_usd"])
    validate_progress_accounting(module.progress, expected_provider=PROVIDER)
    with pytest.raises(Exception, match="mixing forbidden"):
        validate_progress_accounting(module.progress, expected_provider=contract.PROVIDER_COMMAND_CODE)


def test_opencode_runtime_auxiliary_request_has_no_completion_cap(engine):
    project, module, sends, headers, *_ = engine
    module._production_goat_runtime  # installed
    # Directly exercise the normalized wire for an auxiliary domain request.
    from production_goat_runtime import normalize_production_request
    wire = normalize_production_request("glossary_review", kwargs(800), provider=PROVIDER)
    assert wire["model"] == "deepseek-v4.1-flash"
    assert wire["reasoning_effort"] == "low"
    assert "max_completion_tokens" not in wire and "max_tokens" not in wire


def test_opencode_go_rejects_wrong_model_before_accounting(engine):
    project, module, sends, headers, client, budget, prepared, runtime = engine

    def wrong(**body):
        body.pop("extra_headers", None)
        sends.append(body)
        return response(model="deepseek/deepseek-v4.1-flash")
    client.chat.completions.create = wrong
    with pytest.raises(RuntimeError):
        module.journaled_chat_request("chapter_translation", 1, "甲", kwargs())
    with pytest.raises(RuntimeError):
        module.journaled_chat_request("chapter_translation", 1, "甲", kwargs())
    assert len(sends) == 1 and budget.api_calls == 1
    assert budget.unaccounted_provider_response is True and budget.actual_cost_usd == 0
    assert budget.blocked is True


def test_opencode_go_budget_requires_matching_provider_and_conservative_bound(engine):
    project, module, sends, headers, client, budget, prepared, runtime = engine
    from production_goat_runtime import GoatRuntimeError, normalize_production_request
    assert budget.provider == PROVIDER
    wire = normalize_production_request("translation", kwargs(), provider=PROVIDER)
    bound = budget.request_bound(wire, CLOCK().isoformat())
    assert bound["completion_upper"] == 50000 and bound["prompt_upper"] < 1_000_000
    auxiliary = normalize_production_request("glossary_review", kwargs(800), provider=PROVIDER)
    unbounded = budget.request_bound(auxiliary, CLOCK().isoformat())
    assert unbounded["prompt_upper"] == 1_000_000
    assert unbounded["completion_upper"] == 1_000_000
    assert unbounded["credit_equivalent_upper"] == pytest.approx((1_000_000 * 0.30 + 1_000_000 * 1.20) / 1_000_000)
    with pytest.raises(GoatRuntimeError):
        install_goat_runtime(module, provider_client=client, budget=GoatBudget(1, 1.0), provider=PROVIDER)


def test_opencode_go_plan_is_provider_scoped_and_printable(tmp_path, capsys):
    project = _empty_project(tmp_path)
    plan = build_controlled_trial_plan(
        "fixture", repo_root=tmp_path, model_selection="v41-flash",
        provider_selection=PROVIDER, max_api_calls=5, max_credit_equivalent_usd=0.5)
    assert plan["status"] == "READY"
    assert plan["provider"] == "opencode_go"
    assert plan["provider_identity"] == IDENTITY
    assert plan["budget_unit"] == "usd_go_allowance_per_1m_tokens"
    assert plan["thinking"] == "low" and plan["max_output_tokens"] == 50000
    assert plan["max_credit_equivalent_usd"] == 0.5
    assert plan["scheduler_mode"] == "provider_unrestricted"
    assert plan["mode"] == "controlled_one_chapter_trial_plan"
    assert plan["api_calls"] == 0 and plan["project_writes"] == 0
    import controlled_trial_plan as planner
    planner._print_human(plan)
    out = capsys.readouterr().out
    assert "opencode_go" in out and "Go plan allowance USD" in out and "provider_invoice_claimed=false" in out


def test_translate_plan_route_accepts_opencode_go_without_credentials(tmp_path, monkeypatch, capsys):
    import translate
    project = _empty_project(tmp_path)
    monkeypatch.setattr("opencode_go_provider.opencode_go_api_key_scope",
                        lambda: pytest.fail("credentials during plan"))
    code = translate.main(["--novel", "fixture", "--repo-root", str(tmp_path),
        "--provider", "opencode_go", "--model", "v41-flash",
        "--max-api-calls", "4", "--max-credit-equivalent-usd", "1", "--plan-goat-run"])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["provider"] == "opencode_go" and plan["mode"] == "bounded_opencode_go_unattended"
    assert plan["provider_identity"] == IDENTITY


class _KeyScope:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("key_scope")
        return "synthetic-key"

    def __exit__(self, *args):
        return False


def _fake_opencode_runtime(project, monkeypatch, *, limit_sends=None, interrupt=None, empty_first_review=False):
    import opencode_go_provider as provider
    from production_run_lock import held_production_run_lock
    events, sends, operations, audits = [], [], [], []
    empty_review = {"done": False}
    monkeypatch.setattr(provider, "opencode_go_api_key_scope", lambda: _KeyScope(events))
    original_load = launcher.load_production_module

    def load(*args, **kwargs):
        module = original_load(*args, **kwargs)
        module.load_dotenv = lambda: pytest.fail("dotenv forbidden")
        module.OpenAI = lambda **k: pytest.fail("direct provider forbidden")
        original_audit = module.run_periodic_audit

        def audit(start, end):
            audits.append((start, end))
            return original_audit(start, end)
        module.run_periodic_audit = audit
        return module
    monkeypatch.setattr(launcher, "load_production_module", load)

    def create(**wire):
        held_production_run_lock(project.root)
        extra = wire.pop("extra_headers", None)
        assert wire["model"] == "deepseek-v4.1-flash"
        assert wire["reasoning_effort"] == "low"
        records = [json.loads(p.read_text(encoding="utf-8")) for p in
            (project.data_dir / "provider_request_journal").glob("*.json")]
        active = [r for r in records if r["status"] == "started"]
        assert len(active) == 1
        kind = active[0]["operation_kind"]
        chapter = active[0]["chapter"]
        assert extra == {"x-opencode-session": provider.opencode_go_session_id("fixture", chapter)}
        assert active[0]["provider"] == "opencode_go"
        sends.append(wire)
        operations.append((chapter, kind))
        if interrupt is not None:
            interrupt(active[0], len(sends))
        if kind == "chapter_translation":
            assert wire["max_completion_tokens"] == 50000
            person = "Jia" if project.config.source_language == "zh" else "Chulsu"
            text = f"{person} entered the Great Hall. " * 40
            if chapter == 26:
                text += "They reached the Long Gate."
        elif empty_first_review and not empty_review["done"] and kind.startswith("context_glossary_review_"):
            empty_review["done"] = True
            return response(content="", finish="stop", completion=4000, reasoning=4000)
        else:
            assert "max_completion_tokens" not in wire and "max_tokens" not in wire
            prompt = wire["messages"][-1]["content"]
            if "AUDIT TARGETS:\n" in prompt:
                candidates = json.loads(prompt.split("AUDIT TARGETS:\n")[1].split("\nSTRUCTURED FAMILY CONTEXT:")[0])
                text = json.dumps(dict(decisions=[dict(candidate_id=t["candidate_id"], action="keep",
                    english=t["english"], notes="fixture") for t in candidates], issues=[]))
            elif "NEW CANDIDATES:\n" in prompt:
                candidates = json.loads(prompt.split("NEW CANDIDATES:\n")[1].split("\nCHINESE SOURCE:")[0])
                text = json.dumps(dict(decisions=[dict(candidate_id=t["candidate_id"], action="accept",
                    english=t["english"], category=t["category"], notes="fixture") for t in candidates], issues=[]))
            else:
                person = "Jia" if project.config.source_language == "zh" else "Chulsu"
                key = "甲" if project.config.source_language == "zh" else "철수"
                terms = [dict(chinese=key, english=person, category="character")]
                if chapter == 26:
                    gate = "长门" if project.config.source_language == "zh" else "긴문"
                    terms.append(dict(chinese=gate, english="Long Gate", category="location"))
                text = json.dumps(dict(new_terms=terms,
                    continuity_summary=f"{person} entered the Great Hall.", issues=[]))
        return response(content=text)
    monkeypatch.setattr(provider, "create_opencode_go_client", lambda **kwargs: NS(
        chat=NS(completions=NS(create=create)), close=lambda: events.append("closed")))
    return events, sends, operations, audits


def _opencode_arguments(project, calls=100, credit=10):
    return ["--novel", "fixture", "--repo-root", str(project.repository_root),
        "--provider", "opencode_go", "--model", "v41-flash",
        "--max-api-calls", str(calls), "--max-credit-equivalent-usd", str(credit)]


def _opencode_plan(project, capsys, calls=100, credit=10):
    import translate
    args = _opencode_arguments(project, calls, credit)
    assert translate.main(args + ["--plan-goat-run"]) == 0
    return json.loads(capsys.readouterr().out)


def _opencode_execute(project, approved, capsys):
    import translate
    code = translate.main(_opencode_arguments(
        project, approved["max_api_calls"], approved["max_credit_equivalent_usd"]) + [
        "--authorize-goat-run", "--state-fingerprint", approved["state_fingerprint"],
        "--approval-token", approved["approval_token"]])
    output = capsys.readouterr().out
    marker = output.rfind('\n{\n  "mode":')
    return code, json.loads(output[marker + 1:] if marker >= 0 else output)


@pytest.mark.parametrize("language", ["zh", "ko"])
def test_opencode_go_full_novel_bounded_unattended_run(tmp_path, monkeypatch, capsys, language):
    from test_goat_unattended import novel
    project = novel(tmp_path, language)
    events, sends, operations, audits = _fake_opencode_runtime(project, monkeypatch)
    approved = _opencode_plan(project, capsys)
    assert approved["provider_identity"] == IDENTITY
    assert approved["mode"] == "bounded_opencode_go_unattended"
    assert approved["provider"] == "opencode_go"
    code, report = _opencode_execute(project, approved, capsys)
    assert code == 0 and report["status"] == "COMMITTED", json.dumps(report, indent=2, ensure_ascii=False)
    progress = json.loads(project.progress_file.read_text(encoding="utf-8"))
    assert progress["completed"] == list(range(1, 27))
    assert progress["last_completed"] == progress["last_audited_chapter"] == 26
    assert progress["next_chapter"] == 27
    assert progress["provider"] == "opencode_go"
    assert progress["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
    assert progress["accounting"] == "opencode_go_plan_allowance"
    assert progress["provider_invoice_claimed"] is False
    assert audits == [(1, 25), (26, 26)]
    assert [n for n, kind in operations if kind == "chapter_translation"] == list(range(1, 27))
    for n in range(1, 27):
        assert (project.chapter_dir / f"{n:04d}.md").read_text(encoding="utf-8").strip()
        qa = json.loads((project.qa_dir / f"{n:04d}.json").read_text(encoding="utf-8"))
        assert qa["commit_allowed"] and qa["translation_provider"] == "opencode_go"
    assert not list(project.pending_dir.glob("*.md"))
    assert report["provider"] == "opencode_go"
    assert report["actual_credit_equivalent_usd"] > 0
    assert report["provider_invoice_claimed"] is False
    assert report["real_credential_source"] == "opencode_go_env"
    assert events.count("key_scope") == 1 and events.count("closed") == 1
    assert not any(b"synthetic-key" in path.read_bytes() for path in project.root.rglob("*") if path.is_file())
    assert len(json.loads(project.glossary_file.read_text(encoding="utf-8"))["entries"]) == 3
    assert any("periodic_audit" in kind for _, kind in operations)
    assert any("review" in kind for _, kind in operations)
    # The consumed one-use approval cannot be replayed.
    with pytest.raises(ValueError, match="drift"):
        _opencode_execute(project, approved, capsys)


def test_opencode_go_start_route_uses_bounded_provider_selection(tmp_path, monkeypatch, capsys):
    import translate
    from test_goat_unattended import novel
    project = novel(tmp_path, "ko", count=3)
    _fake_opencode_runtime(project, monkeypatch)
    code = translate.main(["--novel", "fixture", "--repo-root", str(tmp_path),
        "--provider", "opencode_go", "--model", "v41-flash", "--start", "--budget-usd", "10"])
    assert code == 0
    output = capsys.readouterr().out
    marker = output.rfind('\n{\n  "status":')
    result = json.loads(output[marker + 1:] if marker >= 0 else output)
    assert result["status"] == "COMPLETE"
    assert result["last_completed"] == 3
    progress = json.loads(project.progress_file.read_text(encoding="utf-8"))
    assert progress["provider"] == "opencode_go"
    assert progress["completed"] == [1, 2, 3]


def test_opencode_go_pending_recovery_commits_existing_paid_translation(tmp_path, monkeypatch, capsys):
    from test_goat_unattended import novel
    from pending_recovery_plan import build_pending_recovery_plan
    from pending_recovery_execute import execute_pending_recovery
    project = novel(tmp_path, "ko", count=2)
    _fake_opencode_runtime(project, monkeypatch)
    approved = _opencode_plan(project, capsys, calls=1, credit=10)
    code, report = _opencode_execute(project, approved, capsys)
    assert code == 0 and report["status"] == "ALLOWANCE_EXHAUSTED", report["status"]
    assert report["pending_chapters"] == [1] and report["last_completed"] == 0
    assert (project.pending_dir / "0001.md").exists()
    recovery_plan = build_pending_recovery_plan("fixture", repo_root=tmp_path,
        model_selection="v41-flash", provider_selection="opencode_go",
        max_api_calls=50, max_credit_equivalent_usd=10)
    assert recovery_plan["status"] == "READY"
    assert recovery_plan["provider"] == "opencode_go"
    assert recovery_plan["provider_identity"] == IDENTITY
    assert recovery_plan["budget_unit"] == "usd_go_allowance_per_1m_tokens"
    assert recovery_plan["translation_generation_allowed"] is False
    result = execute_pending_recovery("fixture", repo_root=tmp_path,
        model_selection="v41-flash", max_api_calls=50, max_cost_usd=None,
        expected_state_fingerprint=recovery_plan["state_fingerprint"],
        approval_token=recovery_plan["approval_token"], provider_selection="opencode_go",
        max_credit_equivalent_usd=10, authorize_paid_recovery=True)
    assert result["status"] == "COMMITTED", result
    assert result["provider"] == "opencode_go"
    assert result["translation_generation_attempted"] is False
    progress = json.loads(project.progress_file.read_text(encoding="utf-8"))
    assert progress["completed"] == [1]
    assert progress["provider"] == "opencode_go"
    assert not (project.pending_dir / "0001.md").exists()


def test_opencode_go_overlapping_batch_mode_uses_provider_runtime(tmp_path, monkeypatch):
    from dataclasses import replace
    from novel_project import BatchModeConfig
    from controlled_trial_execute import _capture_core_runtime, _restore_core_runtime
    import batch_runner
    from test_batch_mode import FakeProvider, CHAPTERS

    class OpencodeFakeProvider(FakeProvider):
        def __init__(self, module):
            super().__init__(module)
            self.headers = []

        def create(self, **body):
            extra = body.pop("extra_headers", None)
            self.headers.append((self.kind(body), extra))
            answer = super().create(**body)
            answer.model = IDENTITY["wire_model"]
            return answer

    project = _empty_project(tmp_path)
    config = replace(project.config, final_chapter=4,
        batch_mode=BatchModeConfig(enabled=True, chapters=2, max_parallel=4, overlap=True))
    project.config_file.write_text(json.dumps(config.to_dict()), encoding="utf-8")
    project.chapters_file.write_text(json.dumps(CHAPTERS, ensure_ascii=False), encoding="utf-8")
    before = _capture_core_runtime()
    try:
        monkeypatch.chdir(project.root)
        prepared = launcher.prepare_production_runtime("v41-flash", project.pending_dir, provider_selection=PROVIDER)
        assert prepared["provider_identity"] == IDENTITY
        module = launcher.load_production_module()
        monkeypatch.setattr(module, "load_dotenv", lambda: pytest.fail("dotenv forbidden"))
        monkeypatch.setattr(module, "OpenAI", lambda *a, **k: pytest.fail("direct client forbidden"))
        module.initialize_production_runtime_state(activate_provider=False, provider_backend=PROVIDER)
        provider = OpencodeFakeProvider(module)
        budget = GoatBudget(100, 2.0, provider=PROVIDER)
        install_goat_runtime(module, provider_client=NS(chat=NS(completions=NS(create=provider.create))),
                             budget=budget, clock=CLOCK, provider=PROVIDER)
        provider.decision["terms"] = [
            {"id": "t001", "source": "张三", "action": "accept", "english": "Zhang San",
             "category": "character", "confidence": "high"},
            {"id": "t002", "source": "禁卫营", "action": "accept", "english": "Imperial Guard Camp",
             "category": "military unit", "confidence": "high"},
            {"id": "t003", "source": "李四", "action": "accept", "english": "Li Si",
             "category": "character", "confidence": "high"},
            {"id": "t004", "source": "龙骧营", "action": "accept", "english": "Dragon Soar Battalion",
             "category": "military unit", "confidence": "low"}]
        for number in (1, 2, 3, 4):
            assert module.process_chapter_after_batch_preparation(number) is True
        assert module.progress["completed"] == [1, 2, 3, 4]
        assert module.progress["provider"] == "opencode_go"
        assert module.progress["pricing_version"] == contract.OPENCODE_GO_PRICING_VERSION
        assert module.progress["accounting"] == "opencode_go_plan_allowance"
        batches = {item["start"]: item for item in batch_runner.manifests(project.data_dir)}
        assert set(batches) == {1, 3} and batches[3]["ahead_of"] == 1
        assert {item["status"] for item in batches.values()} == {batch_runner.COMPLETE}
        events = []
        for path in sorted((project.root / "logs").glob("*.jsonl")):
            events += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        pairs = [(event["event"], event.get("chapter")) for event in events]
        assert pairs.index(("batch_ahead_started", 3)) < pairs.index(("batch_ready", 1))
        assert provider.max_active["all"] <= 4
        assert provider.count("prepass") == 4 and provider.count("translation") == 4
        assert all(header and header["x-opencode-session"].startswith("ses_")
                   for _, header in provider.headers)
        assert len({header["x-opencode-session"] for _, header in provider.headers}) >= 4
        journal = json.loads((project.data_dir / "provider_request_journal" /
                              "0003.batch_source_prepass_b0003.json").read_text(encoding="utf-8"))
        assert journal["provider"] == "opencode_go"
        assert journal["model"] == "deepseek-v4.1-flash"
        assert journal["provider_policy"] == IDENTITY
        assert journal["response"]["stats"]["provider"] == "opencode_go"
        assert "batch_source_prepass:3:3" in module.progress["accounted_api_operation_ids"]
        assert budget.reserved_usd == pytest.approx(0)
    finally:
        _restore_core_runtime(before)


class _OpenCodeReply:
    def __init__(self, content, finish="stop", model=None, prompt=900, completion=300):
        self.id = "fake-open-code"
        self.model = model or IDENTITY["wire_model"]
        self.choices = [NS(finish_reason=finish, message=NS(role="assistant", content=content))]
        self.usage = NS(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion,
                        prompt_tokens_details=NS(cached_tokens=0),
                        completion_tokens_details=NS(reasoning_tokens=0))

    def model_dump(self):
        return {"id": self.id, "model": self.model,
                "choices": [{"finish_reason": self.choices[0].finish_reason,
                             "message": {"role": "assistant", "content": self.choices[0].message.content}}],
                "usage": {"prompt_tokens": self.usage.prompt_tokens,
                          "completion_tokens": self.usage.completion_tokens,
                          "total_tokens": self.usage.total_tokens,
                          "prompt_tokens_details": {"cached_tokens": 0},
                          "completion_tokens_details": {"reasoning_tokens": 0}}}


class _OpenCodeClient:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.headers = []
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **body):
        extra = body.pop("extra_headers", None)
        self.headers.append(extra)
        self.requests.append(body)
        return self.handler(body)


def test_opencode_go_sender_uses_production_identity_and_replays(tmp_path):
    from chapter_review import Sender
    from test_chapter_review import project as review_project, OFF_PEAK
    project = review_project(tmp_path)
    journal_dir = tmp_path / "review_journal"
    budget = GoatBudget(10, 5.0, provider=PROVIDER)
    client = _OpenCodeClient(lambda body: _OpenCodeReply("answer"))
    sender = Sender(project, client, budget, journal_dir, reasoning="high", clock=OFF_PEAK,
                    log=lambda *_: None, provider=PROVIDER, session_namespace="review")
    answer = sender.ask("chapter_review", 1, [{"role": "user", "content": "check"}], 4000,
                        source_sha256="a" * 64, english_sha256="b" * 64)
    assert answer["content"] == "answer" and answer["finish_reason"] == "stop"
    assert client.requests[0]["model"] == "deepseek-v4.1-flash"
    assert client.requests[0]["reasoning_effort"] == "high"
    assert client.requests[0]["max_completion_tokens"] == 4000
    assert client.headers[0]["x-opencode-session"].startswith("ses_")
    journal = json.loads(next(journal_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert journal["provider"] == "opencode_go"
    assert journal["model"] == "deepseek-v4.1-flash"
    assert budget.api_calls == 1 and budget.actual_cost_usd > 0
    replay_client = _OpenCodeClient(lambda body: pytest.fail("replay must not send"))
    replay_sender = Sender(project, replay_client, budget, journal_dir, reasoning="high", clock=OFF_PEAK,
                           log=lambda *_: None, provider=PROVIDER, session_namespace="review")
    replay = replay_sender.ask("chapter_review", 1, [{"role": "user", "content": "check"}], 4000,
                               source_sha256="a" * 64, english_sha256="b" * 64)
    assert replay["replayed"] is True and replay_client.requests == []


def test_opencode_go_review_judge_and_glossary_settle_use_provider(tmp_path):
    import review_judge
    import glossary_settle as gs
    from test_chapter_review import project as review_project, OFF_PEAK, FakeClient, ZHANG, run as run_review
    from test_glossary_settle import project as settle_project, PROFILE, TERMS

    # Review judging over a real review run (the reviewer itself uses a fake command-code client).
    novel, _ = run_review(tmp_path / "judge", FakeClient(findings={1: [ZHANG]}))
    judge_client = _OpenCodeClient(lambda body: _OpenCodeReply(
        json.dumps({"decisions": [{"id": 1, "decision": "approve", "reason": "real error"}]})))
    judge_budget = GoatBudget(10, 5.0, provider=PROVIDER)
    summary = review_judge.judge_review(novel, judge_client, judge_budget, run="0001_0002", clock=OFF_PEAK,
                                        log=lambda *_: None, provider=PROVIDER, parallel=1)
    assert summary["approved"] == 1 and summary["calls"] == 1 and not summary["not_judged"]
    assert judge_client.requests[0]["model"] == "deepseek-v4.1-flash"
    assert judge_client.requests[0]["reasoning_effort"] == "high"
    assert judge_client.headers[0]["x-opencode-session"].startswith("ses_")
    assert json.loads(next((novel.root / "output" / "review" / "0001_0002" / "judge" / "journal").glob("*.json"))
                         .read_text(encoding="utf-8"))["provider"] == "opencode_go"

    # Glossary settling through the same provider-aware Sender.
    project = settle_project(tmp_path / "settle")
    profile = PROFILE
    settler = _OpenCodeClient(lambda body: _OpenCodeReply(json.dumps({"terms": TERMS}, ensure_ascii=False)))
    settle_budget = GoatBudget(10, 5.0, provider=PROVIDER)
    result = gs.propose(project, settler, settle_budget, run="settle", profile=profile, min_count=2,
                        clock=OFF_PEAK, log=lambda *_: None, provider=PROVIDER, parallel=1)
    assert result["calls"] == 1 and result["proposed"] >= 1 and not result["failed_requests"]
    assert settler.requests[0]["model"] == "deepseek-v4.1-flash"
    assert settler.requests[0]["reasoning_effort"] == "high"
    assert settler.headers[0]["x-opencode-session"].startswith("ses_")
    assert settle_budget.actual_cost_usd > 0


def test_opencode_go_term_repair_sender(monkeypatch):
    import term_repair
    import opencode_go_provider as provider
    client = _OpenCodeClient(lambda body: _OpenCodeReply(
        json.dumps({"fixes": [], "fine": [{"term": "x", "why": "ok"}]})))
    monkeypatch.setattr(provider, "create_opencode_go_client", lambda **kwargs: client)
    send = term_repair.send_with_opencode_go("fake", session_id="ses_" + "1" * 32)
    content, finish, stats = send([{"role": "system", "content": "rules"}, {"role": "user", "content": "check"}])
    assert json.loads(content)["fixes"] == [] and finish == "stop"
    assert stats["rate_correct_cost_usd"] > 0
    assert client.requests[0]["model"] == "deepseek-v4.1-flash"
    assert client.requests[0]["reasoning_effort"] == "low"
    assert client.headers == [{"x-opencode-session": "ses_" + "1" * 32}]


def test_opencode_go_glossary_review_empty_reasoning_recovers_once(tmp_path, monkeypatch, capsys):
    from test_goat_unattended import novel
    project = novel(tmp_path, "ko", count=2)
    events, sends, operations, audits = _fake_opencode_runtime(
        project, monkeypatch, empty_first_review=True)
    approved = _opencode_plan(project, capsys, calls=50, credit=10)
    code, report = _opencode_execute(project, approved, capsys)
    assert code == 0 and report["status"] == "COMMITTED", report.get("error")
    progress = json.loads(project.progress_file.read_text(encoding="utf-8"))
    assert progress["completed"] == [1, 2]
    assert progress["provider"] == "opencode_go"
    kinds = [kind for _, kind in operations]
    assert kinds.count("opencode_go_glossary_review_reasoning_empty_recovery") == 1
    review = next(kind for _, kind in operations if kind.startswith("context_glossary_review_"))
    assert review in kinds
    review_journal_path = next((project.data_dir / "provider_request_journal").glob(
        "*opencode_go_glossary_review_reasoning_empty_recovery.json"))
    review_journal = json.loads(review_journal_path.read_text(encoding="utf-8"))
    assert review_journal["provider"] == "opencode_go"
    assert review_journal["status"] == "response_recorded"
    assert review_journal["response"]["stats"]["provider"] == "opencode_go"


def test_opencode_go_cap_failure_recovers_once_and_validates_pending_prefix(engine, tmp_path):
    from production_paid_request_journal import load_matching_journal, paid_request_journal_path
    from production_translation_recovery import run_translation_stage, validate_recovery_provenance
    from production_translation_recovery_prefix import load_recorded_recovery_prefix
    project, module, sends, headers, client, budget, prepared, runtime = engine
    calls = []

    def create(**body):
        extra = body.pop("extra_headers", None)
        calls.append((body, extra))
        if len(calls) == 1:
            return response(content="Jia entered the Great Hall and fought bravely.", finish="length", completion=50000)
        return response(content="Jia entered the Great Hall.", finish="stop", completion=10)
    client.chat.completions.create = create
    request_kwargs = kwargs()
    path = paid_request_journal_path(project.data_dir / "provider_request_journal", "chapter_translation", 1)
    result = run_translation_stage(
        policy=module.current_production_operation_policy(), initial_kwargs=request_kwargs,
        request=lambda operation, body, binding: module.journaled_chat_request(
            operation, 1, "甲", body, **({"translation_text": binding} if binding else {})),
        prove_initial=lambda: load_matching_journal(
            path, module._chat_request_identity("chapter_translation", 1, "甲", request_kwargs)),
        combine_stats=module.combine_stats, emit=lambda *a, **k: None)
    assert result.recovery_used and result.finish_reason == "stop" and not result.failure
    assert result.content == "Jia entered the Great Hall."
    assert len(calls) == 2 and budget.api_calls == 2
    assert all(body["model"] == "deepseek-v4.1-flash" and body["max_completion_tokens"] == 50000
               for body, _ in calls)
    assert calls[0][1] == calls[1][1]
    assert calls[0][1]["x-opencode-session"] == opencode.opencode_go_session_id("fixture", 1)
    stats = result.stats
    assert stats["provider"] == "opencode_go"
    assert len(stats["translation_accepted_operations"]) == 2
    assert stats["cost_usd"] == pytest.approx(sum(item["stats"]["cost_usd"]
                                                    for item in stats["translation_accepted_operations"]))
    provenance = result.pending_provenance()
    assert provenance["opencode_go_reasoning_saturation_recovery_used"] is True
    assert provenance["translation_recovery_used"] is True
    assert provenance["translation_recovery_max_tokens"] == 50000
    assert provenance["translation_provider"] == "opencode_go"
    assert provenance["cap_failure_shape"] == "visible_truncated"
    meta = {**provenance, "translation_stats": stats, "chapter": 1, "finish_reason": "stop"}
    validate_recovery_provenance(meta)
    pending = project.pending_dir / "0001.json"
    pending.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    pending.with_suffix(".md").write_text(result.content, encoding="utf-8")
    from production_provider_runtime import provider_identity
    from production_provider_runtime import canonical_pending_provenance
    records = load_recorded_recovery_prefix(pending, {**meta, "stage": "translation_recovery_recorded"})
    assert len(records) == 2 and records[0]["provider"] == records[1]["provider"] == "opencode_go"
    assert records[1]["operation_kind"] == "opencode_go_chapter_translation_cap_recovery_v1"
    # Pending compatibility accepts the recorded recovery provenance only when fully proven.
    compat_meta = {**meta, **provider_identity(PROVIDER, "v41-flash"), "translation_provider": "opencode_go",
                   "translation_provider_identity": provider_identity(PROVIDER, "v41-flash"),
                   "translation_wire_model": "deepseek-v4.1-flash",
                   "translation_model": "deepseek-flash",
                   "translation_request_sha256": records[0]["wire_request_sha256"]}
    # The model record also needs the logical model and recovery keys for canonical provenance.
    canonical = canonical_pending_provenance(compat_meta, approved_identity=provider_identity(PROVIDER, "v41-flash"))
    assert canonical["translation_provider"] == "opencode_go"
    assert canonical["opencode_go_reasoning_saturation_recovery_used"] is True


def test_opencode_go_state_aggregate_stats_validation():
    from production_accounting import OPENCODE_GO_METADATA, validate_goat_stats
    from noveltranslator_core import validate_stats_record
    ins = {"prompt_tokens": 100, "completion_tokens": 20, "cache_hit_tokens": 10,
           "cache_miss_tokens": 90, "cost_usd": 0.0, "rate_correct_cost_usd": 0.0,
           "pricing_version": contract.OPENCODE_GO_PRICING_VERSION,
           "pricing_period": "off_peak", "pricing_unit": "usd_go_allowance_per_1m_tokens",
           "pricing_mode": "opencode_go_public_ratecard_snapshot",
           "request_started_utc": OFF_PEAK().isoformat(),
           "cache_hit_rate_per_million": 0.003, "cache_miss_rate_per_million": 0.15,
           "output_rate_per_million": 0.60, "cache_write_rate_per_million": None,
           "cached_tokens_exposed": True, "cache_accounting_mode": "reported_cache_exact",
           "cost_semantics": "frozen_ratecard_exact", "cost_exact_under_frozen_ratecard": True,
           "provider_invoice_claimed": False, "pricing_capture_date": "2026-12-15",
           "reasoning_tokens_exposed": False, "reasoning_tokens": None,
           **OPENCODE_GO_METADATA}
    cost = (10 * 0.003 + 90 * 0.15 + 20 * 0.60) / 1_000_000
    ins.update(cost_usd=cost, rate_correct_cost_usd=cost)
    validate_goat_stats(ins)
    aggregate = {**ins, "state_accepted_operations": [
        {"operation_kind": "state_extraction", "operation_id": "a" * 64, "stats": ins},
        {"operation_kind": "state_json_repair", "operation_id": "b" * 64, "stats": ins},
    ]}
    for key in ("prompt_tokens", "completion_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        aggregate[key] = ins[key] * 2
    aggregate["cost_usd"] = aggregate["rate_correct_cost_usd"] = cost * 2
    assert validate_stats_record(aggregate, "synthetic opencode state aggregate") == []


def test_opencode_go_sender_reads_an_all_reasoning_null_answer_as_empty(tmp_path):
    """OpenCode Go returns content None when reasoning spends every token; that is no answer, not an error."""
    from chapter_review import Sender, reasoning_only
    from test_chapter_review import project as review_project, OFF_PEAK
    project = review_project(tmp_path)
    budget = GoatBudget(10, 5.0, provider=PROVIDER)
    client = _OpenCodeClient(lambda body: _OpenCodeReply(None, finish="length", completion=4000))
    sender = Sender(project, client, budget, tmp_path / "journal", reasoning="high", clock=OFF_PEAK,
                    log=lambda *_: None, provider=PROVIDER, session_namespace="review")
    answer = sender.ask("chapter_review", 1, [{"role": "user", "content": "check"}], 4000,
                        source_sha256="a" * 64, english_sha256="b" * 64)
    assert answer["content"] == "" and answer["finish_reason"] == "length" and reasoning_only(answer)
    assert budget.api_calls == 1 and budget.actual_cost_usd > 0
