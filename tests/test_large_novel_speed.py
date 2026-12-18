"""Synthetic data only: the startup snapshot and the audit planner reuse work without changing results."""

import os
from types import SimpleNamespace

import controlled_trial_execute as cte
import retroactive_span_planning as rsp
from noveltranslator_core import RETROACTIVE_SAFE_CATEGORIES
from retroactive_span_planning import normalized_rules, ownership_policy, plan_chapter


def _project(tmp_path, monkeypatch=None):
    root = tmp_path / "novel"
    dirs = {name: root / name for name in ("data", "output", "backup", "logs")}
    for path in dirs.values():
        path.mkdir(parents=True)
    return SimpleNamespace(root=root, data_dir=dirs["data"], output_root=dirs["output"],
                           backup_dir=dirs["backup"], logs_dir=dirs["logs"])


def test_snapshot_rehashes_only_changed_files_and_matches_a_fresh_hash(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    project = _project(tmp_path)
    (project.data_dir / "a.json").write_text("one", encoding="utf-8")
    (project.output_root / "b.md").write_text("two", encoding="utf-8")
    hashed = []
    real = cte._hash_file
    monkeypatch.setattr(cte, "_hash_file", lambda path: hashed.append(path.name) or real(path))

    first = cte._snapshot_mutable_tree(project)
    assert sorted(hashed) == ["a.json", "b.md"]
    assert cte.snapshot_hash_cache_path(project).is_file()
    assert not any(project.root.glob("*.json")), "the novel folder itself must not change"

    hashed.clear()
    assert cte._snapshot_mutable_tree(project) == first
    assert hashed == []

    target = project.output_root / "b.md"
    target.write_text("changed", encoding="utf-8")
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    after = cte._snapshot_mutable_tree(project)
    assert hashed == ["b.md"]
    assert after["output/b.md"] == real(target)
    assert cte._changed_paths(first, after) == ["output/b.md"]


def test_snapshot_ignores_a_damaged_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    project = _project(tmp_path)
    (project.logs_dir / "run.jsonl").write_text("x", encoding="utf-8")
    cache = cte.snapshot_hash_cache_path(project)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("not json", encoding="utf-8")
    snapshot = cte._snapshot_mutable_tree(project)
    assert snapshot == {"logs/run.jsonl": cte._hash_file(project.logs_dir / "run.jsonl")}


def _rule(source="韓", old="Han", new="Hann"):
    return {"chinese": source, "old_english": old, "new_english": new, "category": "character"}


def test_planner_reuses_per_chapter_scans_with_identical_results(monkeypatch):
    policy = ownership_policy({"entries": {
        "韓": {"english": "Han", "category": "character"},
        "韓信": {"english": "Han Xin", "category": "character"},
    }})
    rules = normalized_rules([_rule()])
    source, text = "韓來了。韓信走了。", "Han entered. Han Xin left.".encode("utf-8")
    rsp._PER_TEXT_CACHE.clear()
    expected = plan_chapter(source, text, rules, policy, RETROACTIVE_SAFE_CATEGORIES)

    calls = []
    real = rsp._claim_longest_non_overlapping_occurrences
    monkeypatch.setattr(rsp, "_claim_longest_non_overlapping_occurrences",
                        lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs))
    for _ in range(3):
        assert plan_chapter(source, text, rules, policy, RETROACTIVE_SAFE_CATEGORIES) == expected
    assert calls == []

    other = ownership_policy({"entries": {"韓": {"english": "Han", "category": "character"}}})
    plan_chapter(source, text, rules, other, RETROACTIVE_SAFE_CATEGORIES)
    assert calls, "a different policy object must be scanned afresh"
    rsp._PER_TEXT_CACHE.clear()


def test_opencode_go_all_reasoning_answer_normalizes_as_empty_for_cap_recovery():
    from opencode_go_provider import (accept_opencode_go_response, build_opencode_go_request_identity,
                                      normalize_opencode_go_response)
    wire = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "x"}],
            "max_completion_tokens": 50000}
    raw = {"id": "r1", "model": "deepseek-v4.1-flash",
           "choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": None}}],
           "usage": {"prompt_tokens": 10, "completion_tokens": 50000, "total_tokens": 50010,
                     "completion_tokens_details": {"reasoning_tokens": 50000}}}
    identity = build_opencode_go_request_identity(request_body=wire)
    accepted = accept_opencode_go_response(identity, normalize_opencode_go_response(raw, request_identity=identity))
    assert accepted.content == "" and accepted.finish_reason == "length"
    assert raw["choices"][0]["message"]["content"] is None  # the durable record is untouched
