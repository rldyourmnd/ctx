"""Exercise the published archive contract using generated Pi sessions."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from pathlib import Path

OFFICIAL = "https://github.com/ctxrs/ctx/releases/download/v2.5.0/ctx-linux-x64"
SELECTED = (
    "https://github.com/rldyourmnd/ctx/releases/download/"
    "artifact-4e8cccfe2cfa71b15b1c72ee10b2f231ed759626-linux-x64/ctx-linux-x64"
)
ARTIFACTS = {
    "official": (
        OFFICIAL,
        "b8a23886d99cb7d4e986ddd6e89642238e34eb7f64fa39a57aa870aba169a0b0",
    ),
    "selected": (
        SELECTED,
        "68ca16b06faf314f0518b1fe02b7491607a0a5f161b2511d2f60020d311ea558",
    ),
}
ORIGIN = "example-pine"
VIEW = "history-fixture"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def artifact(label, dest):
    url, expected = ARTIFACTS[label]
    with urllib.request.urlopen(url, timeout=60) as response, dest.open("wb") as stream:
        while chunk := response.read(1024 * 1024):
            stream.write(chunk)
    assert digest(dest) == expected
    dest.chmod(0o700)
    return dest


def pi_session(path, name, day, texts, parent=None):
    rows = [
        {
            "type": "session",
            "version": 3,
            "id": name,
            "cwd": "/example/orchard",
            "timestamp": f"2026-10-{day}T08:30:00Z",
        }
    ]
    if parent:
        rows[0]["parentSession"] = parent
    for i, body in enumerate(texts, 1):
        rows.append(
            {
                "type": "message",
                "id": f"msg-{i}",
                "parentId": None if i == 1 else f"msg-{i - 1}",
                "timestamp": f"2026-10-{day}T08:30:{i:02}Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": body}],
                },
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def run(binary, env, root, *args, error=False):
    reply = subprocess.run(
        [binary, "--data-root", root, *args, "--format", "json"],
        env=env,
        cwd=env["HOME"],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if error:
        assert reply.returncode != 0, (args, reply.stdout)
        return reply.stderr
    if reply.returncode:
        raise RuntimeError(f"{args[0]} {args[1:3]}: {reply.stderr or reply.stdout}")
    return json.loads(reply.stdout)


def ndjson(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def members(path):
    rows = ndjson(path / "inventory.jsonl")
    for row in rows:
        item = path / row["path"]
        assert item.stat().st_size == row["bytes"]
        assert digest(item) == row["sha256"]
    return rows


def member_set(path):
    return Counter((row["path"], row["bytes"], row["sha256"]) for row in members(path))


def fixture(binary, scratch, label):
    def child(name):
        return scratch / name

    env = {
        "PATH": os.defpath,
        "HOME": str(child("home")),
        "USERPROFILE": str(child("home")),
        "LOCALAPPDATA": str(child("data")),
        "APPDATA": str(child("config")),
        "XDG_DATA_HOME": str(child("data")),
        "XDG_STATE_HOME": str(child("state")),
        "XDG_CONFIG_HOME": str(child("config")),
        "XDG_CACHE_HOME": str(child("cache")),
        "XDG_RUNTIME_DIR": str(child("run")),
        "CTX_RUNTIME_DIR": str(child("run")),
        "TMPDIR": str(child("tmp")),
    }
    for path in set(env.values()) - {os.defpath}:
        Path(path).mkdir(mode=0o700, exist_ok=True)
    src = child("pi")
    project = src / "--orchard--"
    pivot = "orchard-primary"
    subagent = "orchard-nested"
    pi_session(project / "primary.jsonl", pivot, "10", ["orchard calibration primary"])
    pi_session(
        project / f"2026-10-10T08-30-00-000Z_{pivot}" / "Journal.jsonl",
        subagent,
        "10",
        ["orchard calibration nested"],
        pivot,
    )
    for i in range(3):
        pi_session(
            project / f"extra-{i}.jsonl",
            f"orchard-extra-{i}",
            f"{11 + i}",
            [f"example row {i} " + ("u" * (11 + i)), "example repeat"],
        )
    data = child("native")

    def cli(root, *args, **kwargs):
        return run(binary, env, root, *args, **kwargs)

    def imp(root, source):
        root.mkdir(mode=0o700, exist_ok=True)
        (root / "config.toml").write_text(
            '[daemon]\nenabled = true\nmode = "source-refresh-only"\n\n[search]\nsemantic = false\n',
            encoding="utf-8",
        )
        args = [binary, "--data-root", root, "daemon", "run", "--force"]
        with subprocess.Popen(
            args,
            env=env,
            cwd=env["HOME"],
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as daemon:
            try:
                for _ in range(80):
                    if daemon.poll() is not None:
                        raise RuntimeError(
                            f"fixture daemon exited: {daemon.stderr.read()}"
                        )
                    try:
                        status = cli(root, "daemon", "status")
                    except RuntimeError:
                        status = {}
                    if status.get("daemon", {}).get("running") and status["daemon"].get(
                        "core_refresh_endpoint", {}
                    ).get("available"):
                        break
                    if status.get("daemon_running"):
                        break
                    if status.get("status") == "running":
                        break
                    time.sleep(0.125)
                else:
                    raise RuntimeError(f"fixture daemon failed readiness: {status}")
                return cli(
                    root,
                    "import",
                    "--provider",
                    "pi",
                    "--path",
                    str(source),
                    "--no-daemon",
                )
            finally:
                if daemon.poll() is None:
                    daemon.terminate()
                    try:
                        daemon.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        daemon.kill()

    def preview(root, *args):
        reply = cli(
            root,
            "archive",
            "export",
            "--origin",
            ORIGIN,
            "--view",
            VIEW,
            "--preview",
            *args,
        )
        assert (
            reply["schema_version"] == 1
            and reply["operation"] == "archive_export_preview"
        )
        return reply["selection"]

    def export(root, archive, *args):
        cli(
            root,
            "archive",
            "export",
            "--origin",
            ORIGIN,
            "--view",
            VIEW,
            "--output",
            str(archive),
            *args,
        )
        verified = cli(root, "archive", "verify", str(archive))
        assert verified["manifest"]["identity"] == {"origin": ORIGIN, "view": VIEW}
        return verified["manifest"]

    def restore(root, archive, *args, **kwargs):
        return cli(root, "archive", "restore", str(archive), *args, **kwargs)

    imp(data, src)
    search = (
        "search",
        "orchard calibration",
        "--provider",
        "pi",
        "--events",
        "--refresh",
        "off",
    )
    all_ids = {row["provider_session_id"] for row in cli(data, *search)["results"]}
    scoped_ids = {
        row["provider_session_id"]
        for row in cli(data, *search, "--primary-only")["results"]
    }
    assert {pivot, subagent} <= all_ids, all_ids
    separates = pivot in scoped_ids and subagent not in scoped_ids
    print(
        f"{label} binary={digest(binary)} Pi primary present={pivot in scoped_ids} "
        f"nested present in all={subagent in all_ids} nested present in primary={subagent in scoped_ids}",
        flush=True,
    )
    if label in ("main", "combined"):
        assert separates
        scoped = json.dumps(
            cli(data, "list", "events", "--scope", "primary", "--provider", "pi")
        )
        assert pivot in scoped and subagent not in scoped

    entire = child("entire")
    full_manifest = export(data, entire)
    expected_members, expected_records = 5, 8
    assert (full_manifest["members"], full_manifest["records"]) == (
        expected_members,
        expected_records,
    )
    partial = child("partial")
    incremental = export(
        data,
        partial,
        "--since",
        "2026-10-12T00:00:00Z",
        "--until",
        "2026-10-13T00:00:00Z",
    )
    assert incremental["members"] == 1 and incremental["records"] == 2
    assert member_set(partial) <= member_set(entire)
    ordinary = child("ordinary")
    restore(ordinary, entire)
    before = cli(ordinary, "sessions", "--limit", "1")["generation_id"]
    restore(ordinary, entire)
    assert cli(ordinary, "sessions", "--limit", "1")["generation_id"] == before
    roundtrip = child("roundtrip")
    export(ordinary, roundtrip)
    assert member_set(roundtrip) == member_set(entire)

    if label == "official":
        error = cli(
            data,
            "archive",
            "export",
            "--origin",
            ORIGIN,
            "--preview",
            "--limit",
            "2",
            error=True,
        )
        assert "--limit" in error
        error = cli(ordinary, "archive", "prune", error=True)
        assert "prune" in error
        print(
            f"{label} full, since, ordinary replay and original member bytes pass; paging/prune missing"
        )
        return

    summaries = []
    after = None
    generation = None
    while True:
        params = ["--limit", "2"]
        if after is not None:
            params += ["--after", after]
        view = preview(data, *params)
        assert view["identity"] == {"origin": ORIGIN, "view": VIEW}
        assert (
            view["selection_complete"]
            and view["selected_conversations"] == expected_members
        )
        binding = (view["generation_id"], view["member_bytes"])
        if generation is None:
            generation = binding
        assert generation == binding and len(binding[0]) == 64
        page = view["conversations"]
        assert 1 <= len(page) <= 2
        summaries.extend(page)
        after = view.get("next_after")
        if after is None:
            break
        assert (
            after == page[-1]["core_session_digest"]
            and len(summaries) < expected_members
        )
    assert len(summaries) == expected_members
    session_ids = [item["core_session_digest"] for item in summaries]
    assert session_ids == sorted(set(session_ids))
    assert sum(item["member_bytes"] for item in summaries) == generation[1]
    assert (
        sum(item["scope"]["retained_records"] for item in summaries) == expected_records
    )
    for i, item in enumerate(summaries):
        assert len(item["core_source_digest"]) == 64
        one = child(f"one-{i}")
        export(
            data,
            one,
            "--source",
            item["core_source_digest"],
            "--session",
            item["core_session_digest"],
        )
        (inv,) = members(one)
        assert inv["bytes"] == item["member_bytes"]
        assert member_set(one) <= member_set(entire)

    growth = child("growth")
    grow_file = growth / "growth.jsonl"
    prune_data = child("prune")
    previous = None
    for rev in range(1, 4):
        pi_session(
            grow_file,
            "growing",
            "15",
            [f"increment {step}" for step in range(1, rev + 1)],
        )
        raw = child(f"raw-{rev}")
        imp(raw, growth)
        arch = child(f"archive-{rev}")
        export(raw, arch)
        if previous is None:
            restore(prune_data, arch)
        else:
            bound = cli(prune_data, "sessions", "--limit", "1")["generation_id"]
            restore(prune_data, arch, error=True)
            assert cli(prune_data, "sessions", "--limit", "1")["generation_id"] == bound
            expectation = child("predecessors.json")
            expectation.write_text(
                json.dumps({previous["path"]: "0" * 64}), encoding="utf-8"
            )
            restore(
                prune_data,
                arch,
                "--expected-predecessors",
                str(expectation),
                error=True,
            )
            assert cli(prune_data, "sessions", "--limit", "1")["generation_id"] == bound
            expectation.write_text(
                json.dumps({previous["path"]: previous["sha256"]}), encoding="utf-8"
            )
            restore(prune_data, arch, "--expected-predecessors", str(expectation))
        (previous,) = members(arch)
    preview_receipt = cli(prune_data, "archive", "prune")
    assert (
        preview_receipt["schema_version"] == 1
        and preview_receipt["operation"] == "archive_prune"
    )
    ready = preview_receipt["receipt"]
    print(f"{label} prune receipt fields={sorted(ready)}", flush=True)
    assert ready["eligible_snapshots"] >= 1 and ready["reclaimed_snapshots"] == 0, ready
    applied = cli(prune_data, "archive", "prune", "--apply")["receipt"]
    assert applied["reclaimed_snapshots"] == ready["eligible_snapshots"], (
        ready,
        applied,
    )
    assert applied["reclaimed_bytes"] == ready["eligible_bytes"], (ready, applied)
    assert (
        cli(prune_data, "archive", "prune", "--apply")["receipt"]["reclaimed_snapshots"]
        == 0
    )
    retained = child("retained")
    export(prune_data, retained)
    assert member_set(retained) == member_set(arch)
    print(
        f"{label} full/since, {(expected_members + 1) // 2}-page preview, {expected_members} exact member byte counts, reselection, ordinary "
        f"replay, predecessor refusal, prune and member integrity pass; reclaimed "
        f"{applied['reclaimed_snapshots']} snapshot(s)"
    )


if __name__ == "__main__":
    label = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="ctxq-", dir="/tmp") as work:
        scratch = Path(work).resolve(strict=True)
        executable = (
            artifact(label, scratch / "ctx")
            if label in ARTIFACTS
            else Path(sys.argv[2]).resolve(strict=True)
        )
        fixture(executable, scratch, label)
