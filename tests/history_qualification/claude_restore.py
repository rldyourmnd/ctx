"""Compare human text and machine activity using an isolated Claude source."""

import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

STAMP = "2026-10-12T13:14:15.000Z"
ORCHARD = "<system-reminder>literal orchard tag</system-reminder>"
RIVER = "<task-notification>literal river tag</task-notification>"
MACHINE = "<task-notification>machine harvest trigger</task-notification>"
FALLBACK = "<system-reminder>unlabelled machine marker</system-reminder>"
PENDING = "unanswered mailbox paragraph"
PARENT = "019fb500-0000-7000-8000-000000000221"
TREE = "synthetic-pine"
VIEW = "fixture"


def queue(body, origin, operation="enqueue"):
    value = {
        "type": "queue-operation",
        "operation": operation,
        "sessionId": PARENT,
        "timestamp": STAMP,
    }
    if origin is not None:
        value["origin"] = {"kind": origin}
        value["isMeta"] = origin != "human"
    if body is not None:
        value["content"] = body
    return value


def turn(id, seq, body, cwd, origin="human", nested=False):
    return {
        "type": "user",
        "uuid": f"019fb511-0000-7000-8000-{seq:012}",
        "sessionId": id,
        "timestamp": STAMP,
        "cwd": cwd,
        "isSidechain": nested,
        "origin": {"kind": origin},
        "isMeta": origin != "human",
        "message": {"role": "user", "content": [{"type": "text", "text": body}]},
    }


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def exercise(binary, mode):
    with tempfile.TemporaryDirectory(prefix="ctxc-", dir="/tmp") as name:
        work = Path(name).resolve(strict=True)
        home = work / "home"
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "XDG_DATA_HOME": str(work / "data"),
            "XDG_STATE_HOME": str(work / "state"),
            "XDG_CONFIG_HOME": str(work / "config"),
            "XDG_CACHE_HOME": str(work / "cache"),
            "XDG_RUNTIME_DIR": str(work / "run"),
            "CTX_RUNTIME_DIR": str(work / "run"),
            "TMPDIR": str(work / "tmp"),
        }
        for value in set(env.values()) - {os.defpath}:
            Path(value).mkdir(mode=0o700, exist_ok=True)
        project = home / ".claude" / "projects" / "-synthetic"
        parent_file = project / f"{PARENT}.jsonl"
        parent_row = turn(
            PARENT, 10, "synthetic orchard parent", "/sample/archive-parent"
        )
        write(
            parent_file,
            [
                parent_row,
                queue(RIVER, "human"),
                queue(None, "human", "dequeue"),
                turn(PARENT, 15, RIVER, "/sample/archive-parent"),
                queue(MACHINE, "machine"),
                queue(FALLBACK, None),
                queue(ORCHARD, "human"),
                queue(PENDING, "human"),
                queue(PENDING, "human"),
            ],
        )
        write(
            project / PARENT / "subagents" / "agent-fixture.jsonl",
            [
                turn(
                    PARENT,
                    20,
                    "synthetic orchard child",
                    "/sample/archive-child",
                    nested=True,
                )
            ],
        )
        native = work / "native"
        native.mkdir(mode=0o700)
        (native / "config.toml").write_text(
            '[daemon]\nenabled = true\nmode = "source-refresh-only"\n[search]\nsemantic = false\n'
        )

        def cli(root, *args, error=False):
            response = subprocess.run(
                [binary, "--data-root", root, *args, "--format=json"],
                env=env,
                cwd=home,
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
            )
            if error:
                assert response.returncode != 0, (args, response.stdout)
                return response.stderr
            if response.returncode != 0:
                raise RuntimeError(
                    f"{args[0]} {args[1:3]}: {response.stderr or response.stdout}"
                )
            return json.loads(response.stdout)

        with subprocess.Popen(
            [binary, "--data-root", native, "daemon", "run", "--force"],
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
                    try:
                        status = cli(native, "daemon", "status").get("daemon", {})
                        if status.get("running") and status.get(
                            "core_refresh_endpoint", {}
                        ).get("available"):
                            break
                    except RuntimeError:
                        pass
                    time.sleep(0.1)
                else:
                    raise RuntimeError("synthetic refresh daemon did not become ready")
                cli(
                    native,
                    "import",
                    "--provider",
                    "claude",
                    "--path",
                    home / ".claude" / "projects",
                    "--no-daemon",
                )
            finally:
                if daemon.poll() is None:
                    daemon.terminate()
                    try:
                        daemon.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        daemon.kill()

        def events(root, *args):
            return cli(root, "list", "events", "--content", "text", *args)["events"]

        rows = events(native, "--provider", "claude")
        human = Counter(
            (row.get("text"), row.get("event_type"), row.get("role")) for row in rows
        )
        for label, body in (
            ("human enqueue", ORCHARD),
            ("human delivered", RIVER),
            ("machine queue record", MACHINE),
            ("unlabelled machine record", FALLBACK),
            ("human repeated enqueue", PENDING),
        ):
            found = [
                (event_type, role, count)
                for (value, event_type, role), count in human.items()
                if value == body
            ]
            print(f"{mode} {label}: {found}", flush=True)

        if mode != "combined":
            return

        pending = [row for row in rows if row.get("text") == PENDING]
        assert len(pending) == 2 and len({row["ctx_event_id"] for row in pending}) == 2
        assert {row["event_type"] for row in pending} == {"queue_enqueue"}
        (child,) = [row for row in rows if row.get("text") == "synthetic orchard child"]
        (parent,) = [
            row for row in rows if row.get("text") == "synthetic orchard parent"
        ]
        assert child["parent_ctx_session_id"] == parent["ctx_session_id"]
        assert child["root_ctx_session_id"] == parent["ctx_session_id"]

        def export(origin, view, workspace, name):
            archive = work / name
            manifest = cli(
                native,
                "archive",
                "export",
                "--origin",
                origin,
                "--view",
                view,
                "--workspace",
                workspace,
                "--output",
                archive,
            )["manifest"]
            assert manifest["members"] == 1
            return archive

        current = export(TREE, VIEW, "/sample/archive-parent", "parent")
        wrong_origin = export(
            "synthetic-poplar", VIEW, "/sample/archive-parent", "wrong-origin"
        )
        wrong_view = export(TREE, "parallel", "/sample/archive-parent", "wrong-view")
        child_archive = export(TREE, VIEW, "/sample/archive-child", "child")
        dest = work / "restore"
        cli(
            dest,
            "archive",
            "restore",
            child_archive,
            "--trusted-origin",
            "synthetic-poplar",
            error=True,
        )
        assert not dest.exists()
        cli(dest, "archive", "restore", child_archive, "--trusted-origin", TREE)
        (restored_child,) = events(dest, "--provider", "claude")
        parent_id = restored_child["parent_ctx_session_id"]
        assert restored_child["root_ctx_session_id"] == parent_id
        assert restored_child["session_relationship"] == "delegated"
        assert restored_child["text"] == child["text"]
        cli(
            dest,
            "archive",
            "restore",
            wrong_origin,
            "--trusted-origin",
            "synthetic-poplar",
        )
        cli(dest, "archive", "restore", wrong_view, "--trusted-origin", TREE)
        cli(dest, "archive", "restore", child_archive)
        unrelated = events(dest)
        assert parent_id not in {row["ctx_session_id"] for row in unrelated}
        (default,) = [row for row in unrelated if row["provider"] == "archive"]
        assert default["ctx_session_id"] != restored_child["ctx_session_id"]
        assert default.get("parent_ctx_session_id") is None
        cli(dest, "archive", "restore", current, "--trusted-origin", TREE)
        matched = events(dest, "--provider", "claude")
        genuine_parent = [
            row
            for row in matched
            if row.get("text") == parent["text"] and row["ctx_session_id"] == parent_id
        ]
        assert len(genuine_parent) == 1
        snapshot = Counter(
            (row["ctx_event_id"], row.get("text")) for row in events(dest)
        )
        generation = cli(dest, "sessions", "--limit", "1")["generation_id"]
        for archive in (current, child_archive):
            cli(dest, "archive", "restore", archive, "--trusted-origin", TREE)
        assert (
            Counter((row["ctx_event_id"], row.get("text")) for row in events(dest))
            == snapshot
        )
        assert cli(dest, "sessions", "--limit", "1")["generation_id"] == generation
        print(
            f"{mode} parent arrival, exact origin/view separation, ordinary/trusted split and replay pass"
        )
        assert human[(ORCHARD, "queue_enqueue", None)] == 1, (
            "explicit human enqueue literal lost"
        )
        assert human[(RIVER, "message", "user")] == 1, (
            "explicit human delivered literal lost"
        )
        assert sum(count for (text, _, _), count in human.items() if text == RIVER) == 1
        assert all(text not in {MACHINE, FALLBACK} for text, _, _ in human)
        print(
            f"{mode} literal human enqueue, exact delivery reconciliation, machine controls "
            "and distinct repeat IDs pass"
        )


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
