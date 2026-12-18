"""Synthetic: setting aside a batch translation recorded raw (no stats) accounts it by replay, sending nothing."""

import json
from types import SimpleNamespace

import batch_runner


def _setup(tmp_path, monkeypatch, record):
    slot = tmp_path / "0141.chapter_translation.json"
    slot.write_text(json.dumps(record), encoding="utf-8")
    accounted, replays = [], []
    monkeypatch.setattr(batch_runner, "_translation_slot", lambda module, number: slot)
    monkeypatch.setattr(batch_runner, "_translation_kwargs", lambda module, batch, number: {"saved": number})
    monkeypatch.setattr(batch_runner, "_account",
                        lambda module, batch, operation_id, stats: accounted.append((operation_id, stats)))
    state = {}
    batch = SimpleNamespace(start=101, chapter=lambda number: state, save=lambda: None)
    module = SimpleNamespace(BACKUP_DIR=str(tmp_path / "backup"), log_event=lambda *a, **k: None,
                             chapter_map={141: {"text": "원문"}},
                             journaled_chat_request=lambda *args: replays.append(args) or {
                                 "replayed": True, "response": {"stats": {"cost_usd": 0.03}}})
    return slot, module, batch, state, accounted, replays


def test_raw_only_record_is_accounted_by_replay_and_moved(tmp_path, monkeypatch):
    record = {"status": "response_recorded", "response": {"raw_response": {"choices": []}}}
    slot, module, batch, state, accounted, replays = _setup(tmp_path, monkeypatch, record)
    batch_runner._set_aside_translation(module, batch, 141, "batch_translation_failed")
    assert replays == [("chapter_translation", 141, "원문", {"saved": 141})]
    assert accounted == [("batch_superseded_translation:101:141", {"cost_usd": 0.03})]
    assert not slot.exists() and state["set_aside"] == "batch_translation_failed"


def test_recorded_stats_are_used_without_replay(tmp_path, monkeypatch):
    record = {"status": "response_recorded", "response": {"stats": {"cost_usd": 0.01}}}
    slot, module, batch, state, accounted, replays = _setup(tmp_path, monkeypatch, record)
    batch_runner._set_aside_translation(module, batch, 141, "batch_missing_dialogue")
    assert replays == []
    assert accounted == [("batch_superseded_translation:101:141", {"cost_usd": 0.01})]


def test_rejected_replay_reads_the_stats_it_stored(tmp_path, monkeypatch):
    record = {"status": "response_recorded", "response": {"raw_response": {}}}
    slot, module, batch, state, accounted, replays = _setup(tmp_path, monkeypatch, record)
    def rejecting(*args):
        enriched = {**record, "response": {**record["response"], "stats": {"cost_usd": 0.02}}}
        slot.write_text(json.dumps(enriched), encoding="utf-8")
        raise RuntimeError("translation response rejected")
    module.journaled_chat_request = rejecting
    batch_runner._set_aside_translation(module, batch, 141, "batch_translation_failed")
    assert accounted == [("batch_superseded_translation:101:141", {"cost_usd": 0.02})]
