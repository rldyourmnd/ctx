"""Check stable Codex event identities across an actual populated predecessor."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from pathlib import Path

BASELINE = "https://github.com/ctxrs/ctx/releases/download/v2.5.0/"
ARTIFACTS = {
    ("Linux", "x86_64"): (
        "ctx-linux-x64",
        "b8a23886d99cb7d4e986ddd6e89642238e34eb7f64fa39a57aa870aba169a0b0",
    ),
    ("Darwin", "arm64"): (
        "ctx-macos-arm64",
        "fb4552ba0eba63da5f1526cd27bc49dbc6475c081c832c8571e3d29814e34401",
    ),
}
SESSION = "019fc100-0000-7000-8000-000000000221"
CONTROL = "019fc100-0000-7000-8000-000000000222"
DATE = "2026-10-19T13:15:"
MATCH = "windrose contact"
ORIGINS = (
    "example-larch",
    "example-fern",
    "example-sand",
    "example-bay",
    "example-plum",
)
VIEW = "native"


def append(path, rows):
    with path.open("a", encoding="utf-8") as stream:
        for record in rows:
            stream.write(json.dumps(record) + "\n")


def message(second, role, text):
    return {
        "timestamp": f"{DATE}{second:02}Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [
                {
                    "type": "input_text" if role == "user" else "output_text",
                    "text": text,
                }
            ],
        },
    }


def prompt(thread, second, text):
    return {"session_id": thread, "ts": 1792415700 + second, "text": text}


def artifact(path):
    name, expected = ARTIFACTS[(platform.system(), platform.machine())]
    with (
        urllib.request.urlopen(BASELINE + name, timeout=60) as source,
        path.open("wb") as target,
    ):
        shutil.copyfileobj(source, target)
    with path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == expected
    path.chmod(0o700)


def test(new, old, work):
    home = work / "home"
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "XDG_DATA_HOME": str(work / "data"),
        "XDG_STATE_HOME": str(work / "state"),
        "XDG_CONFIG_HOME": str(work / "config"),
        "XDG_CACHE_HOME": str(work / "cache"),
        "XDG_RUNTIME_DIR": str(work / "run"),
        "CTX_RUNTIME_DIR": str(work / "run"),
        "TMPDIR": str(work / "tmp"),
        "CODEX_HOME": str(home / ".codex"),
        "CTX_DAEMON_AUTOSTART_OFF": "1",
    }
    for path in set(env.values()) - {os.defpath, "1"}:
        Path(path).mkdir(parents=True, mode=0o700, exist_ok=True)
    codex = home / ".codex"
    rollout_home = codex / "sessions"
    rollout_home.mkdir(mode=0o700)
    (codex / "archived_sessions").mkdir(mode=0o700)
    prompt_path = codex / "history.jsonl"
    rollout = rollout_home / f"rollout-2026-10-19T13-15-00-{SESSION}.jsonl"
    root = work / "native"
    root.mkdir(mode=0o700)
    config = (
        '[daemon]\nenabled = true\nmode = "source-refresh-only"\n'
        '[analytics]\nenabled = false\n[indexing]\nmode = "manual"\n'
        "[search]\nsemantic = false\n"
    )
    (root / "config.toml").write_text(config)

    def cmd(binary, data, *args):
        reply = subprocess.run(
            [binary, "--data-root", data, *args, "--format=json"],
            env=env,
            cwd=home,
            check=False,
            capture_output=True,
            text=True,
            timeout=100,
        )
        if reply.returncode != 0:
            raise RuntimeError(f"{args[0]} {args[1:3]}: {reply.stderr or reply.stdout}")
        return json.loads(reply.stdout)

    def importing(binary):
        return cmd(
            binary,
            root,
            "import",
            "--all",
            "--incremental",
            "--no-blame",
            "--no-daemon",
        )

    def ingest(binary, actions):
        with subprocess.Popen(
            [binary, "--data-root", root, "daemon", "run", "--force"],
            env=env,
            cwd=home,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        ) as daemon:
            try:
                for _ in range(100):
                    if daemon.poll() is not None:
                        raise RuntimeError(daemon.stderr.read())
                    status = cmd(binary, root, "daemon", "status").get("daemon", {})
                    if status.get("running") and status.get(
                        "core_refresh_endpoint", {}
                    ).get("available"):
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("fixture daemon readiness unconfirmed")
                actions()
            finally:
                if daemon.poll() is None:
                    daemon.terminate()
                    try:
                        daemon.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        daemon.kill()

    def sessions(binary, data):
        return cmd(binary, data, "sessions", "--limit", "100")["sessions"]

    def transcript(binary, data, id):
        return cmd(binary, data, "show", "session", id, "--mode=log")["events"]

    def projection(events):
        return Counter(
            (row["ctx_event_id"], row.get("role"), row.get("text")) for row in events
        )

    append(
        prompt_path,
        [
            prompt(SESSION, 1, "map drawn by hand"),
            prompt(SESSION, 2, MATCH),
            prompt(SESSION, 2, MATCH),
            prompt(CONTROL, 2, MATCH),
        ],
    )

    def build_old():
        importing(old)
        assert len(sessions(old, root)) == 2
        append(
            rollout,
            [
                {
                    "timestamp": f"{DATE}00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": SESSION,
                        "timestamp": f"{DATE}00Z",
                        "cwd": "/example/windrose",
                        "originator": "codex_cli_rs",
                        "cli_version": "1.0.0",
                        "source": "cli",
                    },
                },
                message(2, "user", MATCH),
                message(3, "assistant", "west-by-south forecast"),
                message(4, "assistant", "north-by-east forecast"),
            ],
        )
        importing(old)

    ingest(old, build_old)
    old_rows = sessions(old, root)
    split = [row for row in old_rows if row["provider_session_id"] == SESSION]
    assert len(old_rows) == 3 and sorted(row["events"] for row in split) == [3, 3], (
        old_rows
    )
    historical = [
        event for row in split for event in transcript(old, root, row["ctx_session_id"])
    ]
    old_ids = projection(historical)
    assert sum(old_ids.values()) == 6 and len(old_ids) == 6

    def mcp_show(binary, data, session, cursor=None):
        arguments = {"ctx_session_id": session, "mode": "log", "limit": 2}
        if cursor is not None:
            arguments["cursor"] = cursor
        messages = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "show_session", "arguments": arguments},
            },
        ]
        response = subprocess.run(
            [binary, "--data-root", data, "mcp", "serve"],
            input="".join(json.dumps(frame) + "\n" for frame in messages),
            env=env,
            cwd=home,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if response.returncode:
            raise RuntimeError(response.stderr)
        frames = [json.loads(line) for line in response.stdout.splitlines()]
        return next(frame for frame in frames if frame.get("id") == 1)["result"]

    (rollout_session,) = [
        item["ctx_session_id"]
        for item in split
        if "north-by-east forecast"
        in {row["text"] for row in transcript(old, root, item["ctx_session_id"])}
    ]
    same_generation = cmd(old, root, "sessions", "--limit", "1")["generation_id"]
    legacy = mcp_show(old, root, rollout_session)["structuredContent"]
    cursor = legacy["pagination"]["next_cursor"]
    assert isinstance(cursor, str) and cursor
    assert len(legacy["events"]) == 2
    legacy_end = mcp_show(old, root, rollout_session, cursor)["structuredContent"]
    assert len(legacy_end["events"]) == 1 and not legacy_end.get("pagination", {}).get(
        "next_cursor"
    )
    resumed = mcp_show(new, root, rollout_session, cursor)
    landed = resumed.get("structuredContent", {})
    cursor_ok = (
        not resumed.get("isError")
        and not landed.get("pagination", {}).get("next_cursor")
        and [item["ctx_event_id"] for item in landed.get("events", [])]
        == [item["ctx_event_id"] for item in legacy_end["events"]]
    )
    assert (
        cmd(new, root, "sessions", "--limit", "1")["generation_id"] == same_generation
    )
    print(
        f"v2.5.0 MCP physical cursor resumed on unchanged generation={cursor_ok}",
        flush=True,
    )

    new_rows = sessions(new, root)
    (shared,) = [row for row in new_rows if row["provider_session_id"] == SESSION]
    assert len(new_rows) == 2 and shared["events"] == 6, new_rows
    current_id = shared["ctx_session_id"]
    for row in split:
        assert projection(transcript(new, root, row["ctx_session_id"])) == old_ids
    assert projection(transcript(new, root, current_id)) == old_ids

    append(prompt_path, [prompt(SESSION, 5, "pencil correction")])
    append(rollout, [message(6, "assistant", "blue hour prediction")])

    def check_replay():
        importing(new)
        appended = transcript(new, root, current_id)
        assert len(appended) == 8 and len(projection(appended)) == 8
        assert old_ids <= projection(appended)
        assert Counter(row["text"] for row in appended)[MATCH] == 3
        assert {row["text"] for row in appended} >= {
            "pencil correction",
            "blue hour prediction",
        }
        importing(new)
        assert transcript(new, root, current_id) == appended

    ingest(new, check_replay)
    print(
        f"populated v2.5.0: two physical rows -> one {current_id}, six exact prior event IDs preserved; "
        "two appends, three indistinguishable-body observations and exact replay preserved",
        flush=True,
    )

    def export(origin, source, dest):
        return cmd(
            new,
            source,
            "archive",
            "export",
            "--origin",
            origin,
            "--view",
            VIEW,
            "--output",
            dest,
        )["manifest"]

    def members(path):
        return Counter(
            (row["path"], row["sha256"], row["bytes"])
            for row in map(
                json.loads, (path / "inventory.jsonl").read_text().splitlines()
            )
        )

    dest = work / "receiver"
    for origin in ORIGINS:
        archive = work / origin
        manifest = export(origin, root, archive)
        assert manifest["records"] == 9
        cmd(new, root, "archive", "verify", archive)
        cmd(new, dest, "archive", "restore", archive, "--trusted-origin", origin)
        cmd(new, dest, "archive", "restore", archive)

    before = sessions(new, dest)
    assert len(before) == 20
    event_ids = Counter()
    pairs = Counter()
    for row in before:
        provider_id = row["provider_session_id"]
        prov = row["archive_provenance"]
        assert row["provider"] in ("archive", "codex") and prov["origin"] in ORIGINS
        assert row["events"] == (8 if provider_id == SESSION else 1)
        events = transcript(new, dest, row["ctx_session_id"])
        assert len(events) == row["events"]
        pairs[(prov["origin"], row["provider"], provider_id)] += 1
        event_ids.update(row["ctx_event_id"] for row in events)
    assert len(pairs) == 20 and set(pairs.values()) == {1}
    assert len(event_ids) == 90 and set(event_ids.values()) == {1}
    assert (
        len(
            cmd(new, dest, "sessions", "--provider", "codex", "--limit", "100")[
                "sessions"
            ]
        )
        == 10
    )
    for origin in ORIGINS:
        source_archive = work / origin
        cmd(new, dest, "archive", "restore", source_archive, "--trusted-origin", origin)
        roundtrip = work / ("roundtrip-" + origin)
        assert export(origin, dest, roundtrip)["records"] == 9
        assert members(source_archive) == members(roundtrip)
    after = sessions(new, dest)
    assert before == after
    print(
        "five synthetic origins: 20 distinct logical rows and 90 distinct mapped event identities "
        "across ordinary and trusted restore; provider selector and five byte-identical re-exports pass",
        flush=True,
    )

    independent = work / "alias-native"
    independent.mkdir(mode=0o700)
    named = home / "named"
    (named / "sessions").mkdir(parents=True, mode=0o700)
    (named / "archived_sessions").mkdir(mode=0o700)
    alias_home = home / "aliases"
    alias_rollouts = alias_home / "sessions"
    alias_rollouts.mkdir(parents=True, mode=0o700)
    (alias_home / "archived_sessions").mkdir(mode=0o700)
    env["CODEX_HOME"] = str(alias_home)
    (independent / "config.toml").write_text(config)
    body = {
        "timestamp": f"{DATE}00Z",
        "type": "session_meta",
        "payload": {
            "id": SESSION,
            "timestamp": f"{DATE}00Z",
            "cwd": "/example/revisions",
            "originator": "codex_cli_rs",
            "cli_version": "1.0.0",
            "source": "cli",
        },
    }
    for suffix, text in (
        ("", "native active revision"),
        ("_019fc100-0000-7000-8000-000000000223", "retained older revision"),
    ):
        path = alias_rollouts / f"rollout-2026-10-19T13-15-00-{SESSION}{suffix}.jsonl"
        append(path, [body, message(2, "user", text)])

    root = independent
    ingest(old, lambda: importing(old))
    previous_rows = sessions(old, root)
    assert len(previous_rows) == 2 and {
        row["provider_session_id"] for row in previous_rows
    } == {SESSION}
    alias_ids = [row["ctx_session_id"] for row in previous_rows]

    def alias_snapshot():
        selections = sorted(
            (row["ctx_session_id"], row["events"])
            for row in sessions(new, root)
            if row["provider_session_id"] == SESSION
        )
        views = {alias: projection(transcript(new, root, alias)) for alias in alias_ids}
        assert sum(count for _, count in selections) == 2
        return selections, views

    original = alias_snapshot()
    packed = work / "alias-archive"
    assert export("example-rose", root, packed)["records"] == 2
    archive_root = work / "alias-received"
    cmd(new, archive_root, "archive", "restore", packed)
    archive_shape = sorted(row["events"] for row in sessions(new, archive_root))
    append(named / "history.jsonl", [prompt(CONTROL, 4, "unrelated named-root note")])
    (independent / "config.toml").write_text(
        config + f'\n[sources.roots.unrelated]\nprovider = "codex"\npath = "{named}"\n'
    )
    ingest(new, lambda: importing(new))
    revised = alias_snapshot()
    roots_ok = original == revised and archive_shape == sorted(
        count for _, count in original[0]
    )
    assert any(row["provider_session_id"] == CONTROL for row in sessions(new, root))
    print(
        f"stable per-thread rollout aliases with unrelated named root={roots_ok}; "
        f"before={[count for _, count in original[0]]} after={[count for _, count in revised[0]]} "
        f"ordinary restore={archive_shape}",
        flush=True,
    )
    assert cursor_ok and roots_ok, (cursor_ok, roots_ok)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ctxd-", dir="/tmp") as name:
        work = Path(name).resolve(strict=True)
        old = work / "old"
        artifact(old)
        test(Path(sys.argv[1]).resolve(strict=True), old, work)
