"""Qualify portable lexical history and graph search migrations from v2.6.0."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


def qualify(baseline, candidate, root):
    history_root, docs, source = (root / name for name in ("history", "docs", "source"))
    database = root / "graph.db"
    for path in (history_root, docs, source):
        path.mkdir(mode=0o700, parents=True)
    runtime = root / "runtime"
    runtime.mkdir(mode=0o700)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "XDG_RUNTIME_DIR": str(runtime),
        "CTX_ANALYTICS_ENABLED": "false",
        "CTX_LOCAL_USAGE_ENABLED": "false",
        "CTX_UPGRADE_AUTO": "off",
    }

    phrases = (
        "Как и где",
        "Откати релиз",
        "Ёлки растут",
        "Configuring clients",
        "Set --where flag",
        "Register clientConfig",
    )
    session_ids = []
    for number, phrase in enumerate(phrases):
        session_id = f"019fb000-0000-7000-8000-{number:012}"
        session_ids.append(session_id)
        timestamp = f"2026-01-01T00:00:{number:02}Z"
        rows = [
            {"type": "session_meta", "timestamp": timestamp, "payload": {
                "id": session_id, "source": "cli", "cwd": str(docs),
                "timestamp": timestamp, "originator": "codex_cli_rs",
            }},
            {"type": "response_item", "timestamp": timestamp, "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": phrase}],
            }},
        ]
        (source / f"rollout-{session_id}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        (docs / f"note-{number}.md").write_text(f"# {phrase}\n", encoding="utf-8")

    def invoke(executable, *args):
        command = [str(executable), *(str(arg) for arg in args)]
        result = subprocess.run(
            command, cwd=root, env=env | {"CTX_DAEMON_AUTOSTART_EXE": str(executable)}, capture_output=True, text=True, timeout=90
        )
        if result.returncode:
            raise RuntimeError(f"{command!r} failed: {result.stdout} {result.stderr}")
        return json.loads(result.stdout)

    def history(executable, *args):
        return invoke(executable, "--data-root", history_root, *args)

    def status(executable):
        return history(executable, "status", "--format=json")["lexical"]

    def import_history(executable):
        return history(executable, "import", "--provider", "codex", "--path", source,
                       "--no-blame", "--progress", "none", "--format=json")

    def index_graph(executable):
        return invoke(executable, "graph", "index", docs, "--db", database,
                      "--no-semantic", "--json")

    def graph_version():
        with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
            return connection.execute(
                "SELECT search_version FROM metadata WHERE singleton=1"
            ).fetchone()[0]

    def search_history(executable, query):
        return history(executable, "search", "--events", "--backend", "lexical",
                       "--refresh", "off", "--format=json", "--", query)["results"]

    def search_graph(executable, query):
        return invoke(executable, "graph", "search", "--db", database, "--depth", 0,
                      "--kind", "heading", "--json", "--", query)["graph"]["nodes"]

    def assert_first(executable, query, number):
        hits = search_history(executable, query)
        assert hits and hits[0]["provider_session_id"] == session_ids[number], (query, hits)
        nodes = search_graph(executable, query)
        assert nodes and nodes[0]["label"] == phrases[number], (query, nodes)

    import_history(baseline)
    legacy_lexical = status(baseline)
    assert legacy_lexical["lexical_schema_version"] == 23, legacy_lexical
    legacy_graph = index_graph(baseline)
    assert graph_version() == 5
    for query, number in ((phrases[1], 1), ("--where", 4), ("clientConfig", 5)):
        assert_first(baseline, query, number)
        assert_first(candidate, query, number)
    for query in ("елками", "configured"):
        assert not search_history(baseline, query) and not search_graph(baseline, query), query
    assert status(candidate)["generation_id"] == legacy_lexical["generation_id"]
    assert status(candidate)["lexical_schema_version"] == 23
    assert graph_version() == 5

    import_history(candidate)
    upgraded_lexical = status(candidate)
    assert upgraded_lexical["lexical_schema_version"] == 24, upgraded_lexical
    assert upgraded_lexical["generation_id"] != legacy_lexical["generation_id"]
    upgraded_graph = index_graph(candidate)
    assert graph_version() == 6
    assert upgraded_graph["generation"] == legacy_graph["generation"] + 1, upgraded_graph
    assert upgraded_graph["parsed_files"] == 0, upgraded_graph
    assert upgraded_graph["unchanged_files"] == len(phrases), upgraded_graph
    assert index_graph(candidate)["generation"] == upgraded_graph["generation"]

    for query, number in (
        ("как откатить релизы", 1),
        ("елками", 2),
        ("configured", 3),
        ("--where", 4),
        ("clientConfig", 5),
    ):
        assert_first(candidate, query, number)
    for query in ('"configured"', "--configured"):
        assert not search_history(candidate, query) and not search_graph(candidate, query), query

    print("History schema 23 -> 24, graph search v5 -> v6 on unchanged scan, "
          "English and Russian morphology, and literal code/flag/quote controls passed")

    def archive_call(executable, index, *args):
        return invoke(executable, "--data-root", index, *args, "--format=json")

    def archive_events(executable, index):
        rows = archive_call(executable, index, "list", "events", "--content", "text")["events"]
        return {row["ctx_event_id"]: row["text"] for row in rows}

    archive_root = root / "archive-root"
    first_view, second_view = root / "first-view", root / "second-view"
    for snapshot in (first_view, second_view):
        archive_call(candidate, history_root, "archive", "export", "--origin", "synthetic-origin",
                     "--view", snapshot.name, "--output", snapshot)
    archive_call(baseline, archive_root, "archive", "restore", first_view)
    old_archive = archive_call(baseline, archive_root, "status")
    assert old_archive["lexical"]["lexical_schema_version"] == 23
    old_events = archive_events(baseline, archive_root)
    assert len(old_events) == len(phrases)

    # A read-only legacy root can still complete Blame on its pinned Core.
    legacy_copy = root / "legacy-copy"
    shutil.copytree(archive_root, legacy_copy)
    legacy_status = archive_call(candidate, legacy_copy, "status")
    assert legacy_status["refresh"]["status"] == "disabled", legacy_status
    assert legacy_status["lexical"]["search_available"]
    legacy_doctor = archive_call(candidate, legacy_copy, "doctor")
    assert legacy_doctor["source_epoch"]["refresh"]["status"] == "disabled", legacy_doctor
    ready = archive_call(candidate, legacy_copy, "setup", "--wait")
    assert ready["mode"] == "ready" and ready["attribution"]["currentness"] == "current", ready
    after_setup = archive_call(candidate, legacy_copy, "status")
    assert after_setup["lexical"]["generation_id"] == old_archive["lexical"]["generation_id"]
    assert archive_events(candidate, legacy_copy) == old_events

    receipt = archive_call(candidate, archive_root, "archive", "restore", second_view)["receipt"]
    new_archive = archive_call(candidate, archive_root, "status")
    assert new_archive["lexical"]["lexical_schema_version"] == 24
    assert new_archive["lexical"]["generation_id"] == receipt["generation_id"]
    new_events = archive_events(candidate, archive_root)
    assert len(new_events) == 2 * len(phrases) and old_events.items() <= new_events.items()
    assert sorted(new_events.values()) == sorted(phrases * 2)
    replay = archive_call(candidate, archive_root, "archive", "restore", second_view)["receipt"]
    assert replay["generation_id"] == receipt["generation_id"]
    assert archive_events(candidate, archive_root) == new_events
    assert archive_events(baseline, legacy_copy) == old_events
    print("A legacy archive remains readable for Blame and checkpoint recovery. "
          "The first additive restore upgrades the schema, preserves existing event IDs, "
          "and replays without republishing")


if __name__ == "__main__":
    baseline, candidate = (Path(path).resolve(strict=True) for path in sys.argv[1:])
    with tempfile.TemporaryDirectory(prefix="ctx-bilingual-qualification-") as directory:
        qualify(baseline, candidate, Path(directory).resolve(strict=True))
