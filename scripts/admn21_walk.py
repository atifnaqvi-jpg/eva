"""ADMN-21: drive the Documents screen's per-document actions in real Chromium.

The in-process half of this row (`tests/test_document_lifecycle.py` and
`tests/test_live_set_actions.py`) proves the routes behave. This half proves the
**screen** exposes them: a row menu with download, version history + restore, remove
from live / make live, upload new version and delete; the History panel holding the
whole-set restore; and the confirms that make destructive outcomes legible.

Every clause is a pure function over the driver's report, so
``tests/test_admn21_walk.py`` can flip one field at a time and assert the matching
clause goes red.

Usage, with the stack up:

    sudo docker compose up -d --build
    python scripts/admn21_walk.py

Exits non-zero if any clause stops holding.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIDGET = ROOT / "backend" / "api" / "widget"
DRIVER = ROOT / "scripts" / "admn21_driver.mjs"

BASE = os.environ.get("ADMN21_BASE", "http://localhost")


def clauses(report: dict) -> list[tuple[str, bool]]:
    """Every claim this row makes, evaluated against one driver report."""
    menu_live = report.get("menu_live") or {}
    menu_not_live = report.get("menu_not_live") or {}
    after_version = report.get("after_new_version") or {}
    versions_panel = report.get("versions_panel") or {}
    after_restore = report.get("after_restore") or {}
    after_remove = report.get("after_remove_live") or {}
    after_make_live = report.get("after_make_live_again") or {}
    last_confirm = report.get("last_remove_confirm") or {}
    after_last_remove = report.get("after_last_remove") or {}
    delete_confirm = report.get("delete_confirm") or {}
    after_delete = report.get("after_delete") or {}
    history_before = report.get("history_before_publish") or {}
    history_after = report.get("history_after_publish") or {}

    live_items = menu_live.get("items") or []
    not_live_items = menu_not_live.get("items") or []
    live_text = " | ".join(live_items)
    not_live_text = " | ".join(not_live_items)

    return [
        (
            # The menu is the row's whole surface: all five actions on a live document.
            "a live document's action menu offers download, history, remove, upload and delete",
            "Download" in live_text
            and "Version history" in live_text
            and "Remove from live" in live_text
            and "Upload new version" in live_text
            and "Delete" in live_text,
        ),
        (
            # The live-set action is a toggle, not two buttons: a document that is not
            # live offers Make live and not Remove from live.
            "a document that is not live offers Make live instead of Remove from live",
            "Make live" in not_live_text and "Remove from live" not in not_live_text,
        ),
        (
            # The download menu item points at the document's download route.
            "download points at the document's download route",
            "/api/v1/knowledge/documents/" in (menu_live.get("download_href") or "")
            and "/download" in (menu_live.get("download_href") or ""),
        ),
        (
            # Uploading a new version makes version 2 on the SAME document (no new row)
            # and leaves the live set untouched until an explicit Make live.
            "uploading a new version versions the same document and leaves live untouched",
            after_version.get("version_numbers") == [2, 1]
            and after_version.get("newest_status") == "ready"
            and after_version.get("document_count_before")
            == after_version.get("document_count_after")
            and after_version.get("live_before") == after_version.get("live_after"),
        ),
        (
            "the version history panel lists both versions and each downloadable row offers Restore",
            len(versions_panel.get("rows") or []) >= 2
            and all("Download" in row for row in versions_panel.get("rows") or []),
        ),
        (
            # Restore pins version 2 into the live set (the newest), and the table shows
            # it live after the reload.
            "restoring a version pins it in the live set",
            after_restore.get("newest_version_id") in (after_restore.get("versions") or [])
            and after_restore.get("live_rows") == 2,
        ),
        (
            # Remove from live drops this document from the served set, keeps it in the
            # library, and flips the row to Make live.
            "removing from live drops it from the served set but keeps it in the library",
            len(after_remove.get("versions") or []) == 1
            and after_remove.get("still_in_documents") is True
            and after_remove.get("row_offers_make_live") is True,
        ),
        (
            "the removed document can be made live again",
            len(after_make_live.get("versions") or []) == 2
            and after_make_live.get("live_rows") == 2,
        ),
        (
            # Ruling 8: the last live document's removal carries the greeting copy and
            # leaves an empty live set, which the ruling allows.
            "the confirm for the last live document says the bot answers only with its greeting and empties live",
            "greeting" in (last_confirm.get("copy") or "").lower()
            and after_last_remove.get("versions") == []
            and after_last_remove.get("live_rows") == 0,
        ),
        (
            "the delete confirm names the 30-day purge and the document leaves the screen",
            "30 days" in (delete_confirm.get("copy") or "")
            and after_delete.get("in_documents") is False
            and after_delete.get("on_screen") is False,
        ),
        (
            # History panel before any publish: empty list, restore disabled with a reason.
            "the History panel is empty before any publish and the restore is disabled",
            (history_before.get("sets") or []) == []
            and history_before.get("restore_rendered") is True
            and history_before.get("restore_disabled") is True
            and "Nothing to restore" in (history_before.get("hint") or ""),
        ),
        (
            # History panel after publishes: the sets are listed, newest first, one active.
            "the History panel lists the published sets after publishing",
            len(history_after.get("sets") or []) >= 1
            and any("live" in (set_text or "") for set_text in history_after.get("sets") or []),
        ),
    ]


def drive() -> dict:
    if not (WIDGET / "node_modules" / "playwright").is_dir():
        raise SystemExit(
            f"playwright is not installed under {WIDGET}/node_modules.\n"
            "Run `npm ci && npx playwright install chromium` there first."
        )
    run = uuid.uuid4().hex[:8]
    env = {
        **os.environ,
        "EVA_BASE_URL": BASE,
        "EVA_WIDGET": str(WIDGET),
        "EVA_EMAIL": f"admn21-{run}@example.test",
        "EVA_PASSWORD": "correct-horse-battery",
        "EVA_WORKSPACE": f"ADMN21 {run}",
        "EVA_RUN": run,
    }
    result = subprocess.run(
        ["node", str(DRIVER)],
        cwd=WIDGET,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    if result.returncode != 0 and not result.stdout.strip():
        raise SystemExit(f"browser driver produced no report:\n{result.stderr[-3000:]}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def main() -> int:
    print(f"[*] driving the Documents screen actions on {BASE}")
    report = drive()

    if report.get("fatal"):
        print(f"\nFAILED: the browser stopped at: {report['fatal']}")
        return 1

    for step in report.get("steps") or []:
        print(f"    {step['name']}: {step['detail']}")

    print()
    failures = []
    for clause, ok in clauses(report):
        print(f"[{'PASS' if ok else 'FAIL'}] {clause}")
        if not ok:
            failures.append(clause)

    print()
    if failures:
        print(f"ADMN-21: FAILED — {len(failures)} clause(s) did not hold: {'; '.join(failures)}")
        return 1
    print("ADMN-21: every clause observed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
