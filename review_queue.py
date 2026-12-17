"""Items a run flagged and kept going past: data/review_queue.jsonl in each novel.

Append-only and advisory. A failure here never stops translation.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

QUEUE_FILE = "review_queue.jsonl"

SOFT_COMMIT_BLOCKERS = frozenset({"residual_cjk", "residual_source_script", "locked_terminology"})


def add_item(data_dir, *, chapter, kind, detail=""):
    path = Path(data_dir) / QUEUE_FILE
    entry = {"chapter": chapter, "kind": kind, "detail": str(detail)[:500],
             "utc": datetime.now(timezone.utc).isoformat()}
    try:
        # A chapter can close more than one flag, so a closing entry also compares its detail.
        if any(item["chapter"] == chapter and item["kind"] == kind
               and (kind != "flag_resolved" or item["detail"] == entry["detail"]) for item in read_items(data_dir)):
            return
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_items(data_dir):
    path = Path(data_dir) / QUEUE_FILE
    if not path.is_file():
        return []
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return items


def open_items(data_dir):
    """Flags that still need attention. A later flag_resolved item closes a chapter's flag."""
    items = read_items(data_dir)
    resolved = {(item["chapter"], item["detail"]) for item in items if item["kind"] == "flag_resolved"}
    return [item for item in items if item["kind"] not in ("flag_resolved", "flag_retried")
            and (item["chapter"], item["kind"]) not in resolved]


# Flags that can mean story text is missing or wrong, not just a term or a sound to tidy.
SERIOUS_KINDS = ("possible_cut_off", "commit_qa")


def serious_items(data_dir):
    """Open flags that can mean lost or wrong story text, one per chapter and kind, by chapter.

    A run lists these when it stops, so they are not buried among routine term and dialogue flags.
    """
    seen, found = set(), []
    for item in open_items(data_dir):
        key = (item["chapter"], item["kind"])
        if item["kind"] in SERIOUS_KINDS and key not in seen:
            seen.add(key)
            found.append({"chapter": item["chapter"], "kind": item["kind"], "detail": item["detail"]})
    return sorted(found, key=lambda item: (item["chapter"], item["kind"]))


def soften_commit_blockers(qa):
    """Turn repairable reader-visible flaws into flags, so the chapter can commit.

    Only leftover source script and term mismatches qualify. Empty, truncated or
    incomplete output stays a hard failure, because those lose story content.
    """
    blockers = qa.get("commit_blockers", [])
    if qa.get("commit_allowed") or not blockers:
        return qa
    if not all(item.get("type") in SOFT_COMMIT_BLOCKERS for item in blockers):
        return qa
    return {**qa, "commit_allowed": True, "commit_blockers": [], "flagged_blockers": blockers}
