"""ADMN-21's browser gate: the verdict is a pure function, so it can be falsified.

`scripts/admn21_walk.py` decides the row in `clauses(report)`. This file runs in CI
without a browser: take the report the driver would emit, flip one field, and assert
the matching clause goes red. A gate whose verdict is computed inline beside the
browser can only be verified by running the browser.

The driver is also asserted not to compute a verdict of its own, and the screen's
source is asserted to expose the controls the row names — the per-document actions
are what this row ships, so a screen that dropped one would pass every server test.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WALK = ROOT / "scripts" / "admn21_walk.py"
DRIVER = ROOT / "scripts" / "admn21_driver.mjs"
PAGE = ROOT / "dashboard" / "app" / "knowledge" / "page.tsx"
API_CLIENT = ROOT / "dashboard" / "lib" / "api.ts"


def _load():
    name = "eva_admn21_walk"
    spec = importlib.util.spec_from_file_location(name, WALK)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


WALK_MODULE = _load()


def good_report() -> dict:
    return {
        "menu_live": {
            "items": [
                "Download",
                "Version history",
                "Remove from live",
                "Upload new version",
                "Delete",
            ],
            "download_href": "/api/v1/knowledge/documents/abc/download?version_id=v1",
        },
        "menu_not_live": {"items": ["Download", "Version history", "Make live", "Upload new version", "Delete"]},
        "after_new_version": {
            "version_numbers": [2, 1],
            "newest_status": "ready",
            "live_before": ["v1"],
            "live_after": ["v1"],
            "document_count_before": 3,
            "document_count_after": 3,
        },
        "versions_panel": {
            "rows": ["2 shipping-updated.md ready 1 Download Restore", "1 a.md live 1 Download"],
        },
        "after_restore": {"versions": ["v2", "v1"], "newest_version_id": "v2", "live_rows": 2},
        "after_remove_live": {
            "confirm_copy": "Remove “Q” from live? Visitors will stop being answered from this document.",
            "versions": ["v1"],
            "still_in_documents": True,
            "row_offers_make_live": True,
            "live_rows": 1,
        },
        "after_make_live_again": {"versions": ["v2", "v1"], "live_rows": 2},
        "last_remove_confirm": {
            "copy": "Remove “Q” from live? This is the only document live. The bot will answer only with its greeting."
        },
        "after_last_remove": {"versions": [], "live_rows": 0},
        "delete_confirm": {
            "copy": "Delete “Q”? Its content, chunks and embeddings are purged after 30 days. This cannot be undone."
        },
        "after_delete": {"in_documents": False, "on_screen": False, "versions": [], "live_rows": 0},
        "history_before_publish": {
            "sets": [],
            "restore_rendered": True,
            "restore_disabled": True,
            "hint": "Nothing to restore yet. This appears once you publish a second time.",
        },
        "history_after_publish": {
            "sets": ["Published · live — 2 documents", "Published — 1 document"],
            "restore_rendered": True,
            "restore_disabled": False,
            "hint": "Goes back to the set served before the current one — 1 document, all of it.",
        },
        "fatal": None,
        "steps": [],
    }


def verdict(report: dict) -> dict[str, bool]:
    return dict(WALK_MODULE.clauses(report))


def test_the_observed_walk_satisfies_every_clause() -> None:
    results = verdict(good_report())
    assert len(results) == 12
    assert all(results.values()), [name for name, ok in results.items() if not ok]


def test_every_clause_has_a_mutation_that_makes_it_fail() -> None:
    mutations = {
        "a live document's action menu offers download, history, remove, upload and delete": lambda r: r[
            "menu_live"
        ].__setitem__("items", ["Download", "Version history", "Upload new version", "Delete"]),
        "a document that is not live offers Make live instead of Remove from live": lambda r: r[
            "menu_not_live"
        ].__setitem__("items", ["Download", "Version history", "Remove from live", "Delete"]),
        "download points at the document's download route": lambda r: r["menu_live"].__setitem__(
            "download_href", "/api/v1/knowledge/documents/abc"
        ),
        "uploading a new version versions the same document and leaves live untouched": lambda r: r[
            "after_new_version"
        ].__setitem__("live_after", ["v2", "v1"]),
        "the version history panel lists both versions and each downloadable row offers Restore": lambda r: r[
            "versions_panel"
        ].__setitem__("rows", ["2 shipping-updated.md ready 1 Download Restore"]),
        "restoring a version pins it in the live set": lambda r: r["after_restore"].__setitem__(
            "versions", ["v1"]
        ),
        "removing from live drops it from the served set but keeps it in the library": lambda r: r[
            "after_remove_live"
        ].__setitem__("still_in_documents", False),
        "the removed document can be made live again": lambda r: r[
            "after_make_live_again"
        ].__setitem__("versions", ["v1"]),
        "the confirm for the last live document says the bot answers only with its greeting and empties live": lambda r: r[
            "last_remove_confirm"
        ].__setitem__("copy", "Remove “Q” from live?"),
        "the delete confirm names the 30-day purge and the document leaves the screen": lambda r: r[
            "delete_confirm"
        ].__setitem__("copy", "Delete “Q”?"),
        "the History panel is empty before any publish and the restore is disabled": lambda r: r[
            "history_before_publish"
        ].__setitem__("restore_disabled", False),
        "the History panel lists the published sets after publishing": lambda r: r[
            "history_after_publish"
        ].__setitem__("sets", []),
    }
    names = set(verdict(good_report()))
    assert set(mutations) == names, "a clause has no mutation, or a mutation names no clause"

    for clause, mutate in mutations.items():
        data = copy.deepcopy(good_report())
        mutate(data)
        results = verdict(data)
        assert results[clause] is False, f"mutation did not falsify: {clause}"


def _code_only(source: str) -> str:
    no_blocks = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", no_blocks)


def test_the_driver_computes_no_verdict_of_its_own() -> None:
    code = _code_only(DRIVER.read_text())
    for forbidden in ("clauses(", "process.exit"):
        assert forbidden not in code
    for token in ("PASS", "FAILED"):
        assert not re.search(rf"[\"'`]\s*{token}\s*[\"'`]", code)


def test_the_driver_never_calls_the_document_mutations_through_the_api() -> None:
    """The row is a UI walk: the mutations must be clicks on the screen's controls."""
    code = _code_only(DRIVER.read_text())
    # No fetch/post to the remove/delete/activate routes: only waitForResponse observes.
    for path in ("/remove", "/activate"):
        assert not re.search(rf"fetch\([^)]*{path}", code)
    assert not re.search(r"fetch\([^)]*method:\s*\"DELETE\"", code)


def test_the_page_exposes_the_row_actions_and_history_panel() -> None:
    source = PAGE.read_text()
    for label in (
        "Download",
        "Version history",
        "Remove from live",
        "Make live",
        "Upload new version",
        "Delete",
    ):
        assert label in source, f"the row menu is missing {label!r}"
    assert "Restore previous set" in source
    assert "Publish history" in source
    assert "30 days" in source
    assert "greeting" in source


def test_the_client_hits_the_admn_20_and_know_11_routes() -> None:
    source = API_CLIENT.read_text()
    for path in (
        "/versions",
        "/activate",
        "/remove",
        "/download",
        "/api/v1/knowledge/sets",
    ):
        assert path in source, f"the client is missing {path!r}"
    assert "export function listKnowledgeSets" in source
    assert "export function activateVersion" in source
    assert "export function removeFromLive" in source
    assert "export function deleteDocument" in source
    assert "export function uploadVersion" in source


def test_the_report_shape_the_driver_emits_is_the_one_the_clauses_read() -> None:
    source = DRIVER.read_text()
    for field in (
        "menu_live",
        "menu_not_live",
        "after_new_version",
        "versions_panel",
        "after_restore",
        "after_remove_live",
        "after_make_live_again",
        "last_remove_confirm",
        "after_last_remove",
        "delete_confirm",
        "after_delete",
        "history_before_publish",
        "history_after_publish",
    ):
        assert field in source, f"driver does not emit {field!r}"
    assert all(name in source for name in good_report() if name != "steps")


def test_the_walk_gate_is_one_command_that_can_fail() -> None:
    source = WALK.read_text()
    assert "def clauses(" in source
    assert "return 1" in source and "return 0" in source
    assert "except SystemExit" not in source
