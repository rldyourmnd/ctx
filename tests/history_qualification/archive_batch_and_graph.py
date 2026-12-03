"""Qualify archive completion, batch identities and graph search on a built ctx."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def run_fixture(executable, root):
    env = dict(
        os.environ,
        CTX_ANALYTICS_ENABLED="false",
        CTX_LOCAL_USAGE_ENABLED="false",
        CTX_UPGRADE_AUTO="off",
        CODEX_HOME=str(root / "codex-home"),
        XDG_CONFIG_HOME=str(root / "config"),
    )
    env.pop("CTX_DAEMON_AUTOSTART_OFF", None)
    # The synthetic manual import needs its own finite worker.
    env.pop("CI", None)

    def invoke(*args):
        command = [str(executable), *(str(arg) for arg in args)]
        result = subprocess.run(
            command, cwd=root, env=env, capture_output=True, text=True, timeout=60
        )
        if result.returncode:
            raise RuntimeError(f"{command!r} failed: {result.stdout} {result.stderr}")
        return json.loads(result.stdout)

    def history(index, *args):
        return invoke("--data-root", index, *args, "--format=json")

    source = root / "source"
    source.mkdir(mode=0o700)
    (source / "config.toml").write_text('[indexing]\nmode = "manual"\n', encoding="utf-8")
    sid = "019fb000-0000-7000-8000-000000000601"
    transcript = root / f"rollout-{sid}.jsonl"
    rows = [
        {"type": "session_meta", "timestamp": "2026-01-01T00:00:00Z",
         "payload": {"id": sid, "source": "cli", "cwd": str(root),
                                            "timestamp": "2026-01-01T00:00:00Z",
                                            "originator": "codex_cli_rs"}},
        {"type": "response_item", "timestamp": "2026-01-01T00:00:01Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "A retained synthetic event."}]}},
    ]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    history(source, "import", "--provider", "codex", "--path", transcript, "--no-blame")

    serial = root / "serial"
    batch = root / "batch"
    snapshots = []
    for view in ("first-view", "second-view"):
        snapshot = root / view
        history(source, "archive", "export", "--origin", "synthetic-origin", "--view", view,
                "--output", snapshot)
        history(serial, "archive", "restore", snapshot)
        snapshots.append(snapshot)
    receipt = history(batch, "archive", "restore", *snapshots)["batch_receipt"]
    assert len(receipt["receipts"]) == 2
    assert all(item["generation_id"] == receipt["generation_id"] for item in receipt["receipts"])
    before = history(batch, "status")
    assert before["refresh"]["status"] == "disabled"
    assert before["attribution"]["currentness"] == "not_materialized"
    assert history(batch, "doctor")["ok"]
    history(batch, "import", "--all")
    history(serial, "setup", "--wait")
    for index in (batch, serial):
        assert history(index, "status")["attribution"]["currentness"] == "current"

    def events(index):
        rows = history(index, "list", "events", "--content", "text")["events"]
        return sorted((row["ctx_event_id"], row["archive_provenance"]["view"], row["text"])
                      for row in rows)

    assert len(events(batch)) == 2
    assert events(batch) == events(serial)
    replay = history(batch, "archive", "restore", *snapshots)["batch_receipt"]
    assert replay["generation_id"] == receipt["generation_id"]

    docs = root / "docs"
    docs.mkdir()
    broad = "alpha bravo charlie delta echo foxtrot golf hotel"
    for number in range(12):
        (docs / f"note-{number}.md").write_text(f"# Note {number}\n\n{broad}.\n", encoding="utf-8")
    (docs / "rare.md").write_text("# Zephyr marker\n\nA synthetic note.\n", encoding="utf-8")
    database = root / "graph.db"
    invoke("graph", "index", docs, "--db", database, "--no-semantic", "--json")
    graph = invoke("graph", "search", f"{broad} zephyr", "--db", database,
                   "--budget", "10000", "--json")
    assert "term_limit" in graph["truncation_reasons"]
    assert any(node["file"] == "rare.md" for node in graph["graph"]["nodes"])
    print("Archive Blame and health, batch view identities and replay, and bounded graph search passed")


with tempfile.TemporaryDirectory(prefix="ctx-archive-qualification-") as directory:
    run_fixture(Path(sys.argv[1]).resolve(strict=True), Path(directory).resolve(strict=True))
