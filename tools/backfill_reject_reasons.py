"""Restore reject reasons the review record never kept.

``categories_json`` was filled only by classifying typed feedback text, so a
Reject with a reason picked and no note was stored as ``[]``. The pick was never
lost to the run - it drove ``plan_revision``, and ``revision_node`` raises
without one - so every dropped reason is still recoverable from the audit trail:
the ``revision_planned`` event that follows a decision carries the reason that
decision produced.

A rejection on the final round is *correctly* empty: no revision rounds remain,
so the reason keyboard is never shown and there is nothing to recover. Those are
left alone rather than guessed at.

The reason is written to both its own column and the derived category view, so
a later ``refresh_classifications`` rebuilds the view without losing it.

Read-only unless --apply is passed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

DEFAULT_REPO = Path(__file__).resolve().parent.parent
FEEDBACK_DB = "runs/.alcaraz-attack-pipeline-feedback/reviewer_feedback.sqlite"
AUDIT_DIR = "runs/.alcaraz-attack-pipeline-audit"

sys.path.insert(0, str(DEFAULT_REPO))
from models import MAX_FEEDBACK_CATEGORIES  # noqa: E402
from services.reviewer_feedback import FeedbackCategory  # noqa: E402


def reason_for(record_id: int, thread_id: str, audit: Path) -> str | None:
    """The reason the audit says this decision produced, if it produced one."""

    events_path = audit / thread_id / "events.jsonl"
    if not events_path.exists():
        return None
    # One torn or hand-mangled line must not abort the whole recovery; the
    # other audit readers tolerate per-line damage the same way.
    events = []
    for line in events_path.open():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    for index, event in enumerate(events):
        if event.get("event_type") != "approval_worker_decision":
            continue
        if event.get("payload", {}).get("feedback_record_id") != record_id:
            continue
        # The revision, when there is one, is planned before any later decision.
        for following in events[index + 1:]:
            kind = following.get("event_type")
            if kind == "approval_worker_decision":
                return None
            if kind == "revision_planned":
                return following["payload"].get("reason")
        return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the recovered reasons; otherwise only report what would change",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=DEFAULT_REPO,
        help="checkout holding the live runs/ directory (default: this script's)",
    )
    args = parser.parse_args()

    database = args.repo / FEEDBACK_DB
    audit = args.repo / AUDIT_DIR
    if not database.exists():
        print(f"no feedback ledger at {database}", file=sys.stderr)
        return 1

    connection = sqlite3.connect(database)
    # Keyed on the reason column, which is the durable record. Rows whose
    # categories were filled by an earlier run of this tool still need it set.
    rows = connection.execute(
        "SELECT id, thread_id, substr(created_at, 1, 19), categories_json "
        "FROM reviewer_feedback WHERE approved = 0 AND reason IS NULL ORDER BY id"
    ).fetchall()

    recovered: list[tuple[int, str, str]] = []
    for record_id, thread_id, created_at, categories_json in rows:
        reason = reason_for(record_id, thread_id, audit)
        if reason is None:
            print(f"  skip  {record_id:>3}  {created_at}  no revision followed")
            continue
        try:
            FeedbackCategory(str(reason))
        except ValueError:
            # Every reader parses this column with FeedbackCategory(...), so a
            # value outside today's enum must never reach the ledger.
            print(
                f"  skip  {record_id:>3}  {created_at}  "
                f"unrecognised reason {reason!r}"
            )
            continue
        # The reason leads the derived view; anything already classified from
        # the note stays behind it rather than being thrown away. Same cap and
        # encoding as FeedbackStore.record, so a refresh does not rewrite it.
        existing = [c for c in json.loads(categories_json) if c != reason]
        merged = json.dumps(
            [reason, *existing][:MAX_FEEDBACK_CATEGORIES],
            separators=(",", ":"),
        )
        recovered.append((record_id, reason, merged))
        print(f"  fill  {record_id:>3}  {created_at}  {reason}")

    if not args.apply:
        print(f"\n{len(recovered)} recoverable, {len(rows) - len(recovered)} correctly empty")
        print("dry run - pass --apply to write")
        return 0

    with connection:
        for record_id, reason, merged in recovered:
            connection.execute(
                "UPDATE reviewer_feedback SET categories_json = ?, reason = ? "
                "WHERE id = ?",
                (merged, reason, record_id),
            )
    print(f"\nwrote {len(recovered)} reasons")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
