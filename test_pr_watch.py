#!/usr/bin/env python3
"""Offline tests for pr_watch.py — no network, no gh. Run: python3 test_pr_watch.py"""
from contextlib import redirect_stdout
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "pr_watch.py")


def run(args, env):
    return subprocess.run([sys.executable, SCRIPT] + args, capture_output=True,
                          text=True, env=env, cwd=tempfile.gettempdir())


def iso(days_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))


def main():
    sys.path.insert(0, HERE)
    tmp = tempfile.mkdtemp(prefix="prwatch-test-")
    cfg_path = os.path.join(tmp, "pr_watch.json")
    state = os.path.join(tmp, "state")
    env = dict(os.environ, PR_WATCH_CONFIG=cfg_path, PR_WATCH_STATE=state)
    fails, total = [], [0]

    def check(name, cond):
        total[0] += 1
        print(("PASS" if cond else "FAIL") + " " + name)
        if not cond:
            fails.append(name)

    # 1. --add parses PR and issue urls, dedupes, survives a missing config file
    r = run(["--add", "https://github.com/o/r/pull/1", "--dry-run"], env)
    check("add dry-run: missing config is not created",
          r.returncode == 0 and not os.path.exists(cfg_path)
          and "+ o/r#1" in r.stdout and "dry-run: not saved" in r.stdout)
    r = run(["--add", "https://github.com/o/r/pull/1",
             "https://github.com/o/r/issues/2", "not-a-url"], env)
    cfg = json.load(open(cfg_path))
    check("add: two rows from pr+issue urls", len(cfg["prs"]) == 2)
    check("add: bad url reported not crashed", "could not parse" in r.stdout and r.returncode == 0)
    r = run(["--add", "https://github.com/o/r/pull/1"], env)
    check("add: idempotent", "already in ledger" in r.stdout
          and len(json.load(open(cfg_path))["prs"]) == 2)
    before = open(cfg_path, "rb").read()
    r = run(["--add", "https://github.com/o/r/issues/3", "--dry-run"], env)
    check("add dry-run: existing config stays byte-identical",
          r.returncode == 0 and open(cfg_path, "rb").read() == before
          and "+ o/r#3" in r.stdout and "dry-run: not saved" in r.stdout)

    # 2. digest classification: ball-with-us / graves / waiting / closed / bots
    cfg = {"authors": ["me", "OtherAuthor"], "grave_days": 3, "prs": [
        {"repo": "o/r", "number": 1},   # stranger wrote last -> ball with us
        {"repo": "o/r", "number": 2},   # we wrote last, 10d silence -> grave
        {"repo": "o/r", "number": 3},   # we wrote last, 1d silence -> waiting
        {"repo": "o/r", "number": 4},   # closed+merged
        {"repo": "o/r", "number": 5},   # bot wrote last, fresh -> NOT ball with us
        {"repo": "o/r", "number": 6},   # no snapshot -> ball with us (run a tick)
        {"repo": "o/r", "number": 7},   # mixed-case config, lowercase comment -> waiting
        {"repo": "o/r", "number": 8},   # lowercase config, mixed-case comment -> waiting
    ]}
    json.dump(cfg, open(cfg_path, "w"))
    os.makedirs(state, exist_ok=True)
    snaps = {
        1: {"state": "open", "issue_comments": [{"id": 1, "user": "stranger", "at": iso(1)}]},
        2: {"state": "open", "issue_comments": [{"id": 1, "user": "me", "at": iso(10)}]},
        3: {"state": "open", "issue_comments": [{"id": 1, "user": "me", "at": iso(1)}]},
        4: {"state": "closed", "merged": True, "issue_comments": []},
        5: {"state": "open", "issue_comments": [{"id": 1, "user": "ci[bot]", "at": iso(0)}]},
        7: {"state": "open", "issue_comments": [{"id": 1, "user": "otherauthor", "at": iso(1)}]},
        8: {"state": "open", "review_comments": [{"id": 1, "user": "Me", "at": iso(1)}]},
    }
    for n, s in snaps.items():
        s.setdefault("created_at", iso(20))
        json.dump(s, open(os.path.join(state, "o__r-%d.json" % n), "w"))
    r = run(["--digest"], env)
    out = r.stdout
    check("digest: stranger -> BALL WITH US", "o/r#1 — last word by stranger" in out)
    check("digest: 10d our silence -> grave", "o/r#2 — silent 10d" in out)
    check("digest: 1d -> waiting", "o/r#3 — silent 1d" in out)
    check("digest: merged -> closed", "o/r#4 — MERGED" in out)
    check("digest: bot last != ball with us", "o/r#5 — last word" not in out)
    check("digest: no snapshot -> flagged", "o/r#6 — no snapshot" in out)
    waiting = out.split("waiting on them", 1)[1].split("\n\n", 1)[0]
    check("digest: mixed-case configured author -> waiting",
          "o/r#7 — silent 1d" in waiting and "o/r#7 — last word" not in out)
    check("digest: mixed-case comment author -> waiting",
          "o/r#8 — silent 1d" in waiting and "o/r#8 — last word" not in out)
    check("digest: displayed author keeps original case",
          "o/r#8 — activity 1d ago by Me" in out)

    # 2b. state filename collision regression: a-b/c vs a/b-c must differ
    import pr_watch as pwmod
    check("state path: a-b/c != a/b-c",
          pwmod.state_path("a-b/c", 1) != pwmod.state_path("a/b-c", 1))

    # 2c. --digest --send must honor --dry-run.
    # The alert command is a local script only: no real delivery or network.
    marker = os.path.join(tmp, "alert.txt")
    alert_script = os.path.join(tmp, "alert.py")
    open(alert_script, "w").write(
        'import sys\n'
        'with open(sys.argv[1], "w", encoding="utf-8") as f:\n'
        '    f.write(sys.stdin.read())\n')
    cmd = [sys.executable, alert_script, marker]
    cfg["alert_cmd"] = (subprocess.list2cmdline(cmd) if os.name == "nt"
                        else " ".join(shlex.quote(arg) for arg in cmd))
    json.dump(cfg, open(cfg_path, "w"))
    r = run(["--digest", "--send", "--dry-run"], env)
    check("digest dry-run: alert command is not run",
          r.returncode == 0 and not os.path.exists(marker))
    check("digest dry-run: digest and unsent notice are printed",
          "positions in the ledger" in r.stdout and "dry-run: digest NOT sent" in r.stdout)
    if os.path.exists(marker):
        os.remove(marker)
    r = run(["--digest", "--send"], env)
    check("digest send: alert command still receives the digest",
          r.returncode == 0 and os.path.isfile(marker)
          and "positions in the ledger" in open(marker, encoding="utf-8").read())
    cfg.pop("alert_cmd")

    # 3. break it on purpose: corrupt config
    open(cfg_path, "w").write("{ not json")
    r = run([], env)
    check("broken config: exit 2 + heartbeat", r.returncode == 2 and "config-error" in r.stdout)

    # 4. break it on purpose: corrupt state file is a first-run, not a crash
    json.dump(cfg, open(cfg_path, "w"))
    open(os.path.join(state, "o-r-1.json"), "w").write("garbage")
    r = run(["--digest"], env)
    check("corrupt state: digest survives", r.returncode == 0 and "no snapshot" in r.stdout)

    # 5. merge-write keeps the other writer's rows
    import pr_watch as pw
    base = {"authors": ["me"], "prs": [{"repo": "a/a", "number": 1}]}
    json.dump(base, open(cfg_path, "w"))
    mine = json.load(open(cfg_path))
    # another machine writes a different row between our read and write
    other = {"authors": ["me"], "prs": [{"repo": "a/a", "number": 1}, {"repo": "b/b", "number": 9}]}
    json.dump(other, open(cfg_path, "w"))
    mine["prs"].append({"repo": "c/c", "number": 7})
    os.environ["PR_WATCH_CONFIG"] = cfg_path
    pw.save_config(cfg_path, mine)
    rows = {(p["repo"], p["number"]) for p in json.load(open(cfg_path))["prs"]}
    check("merge-write: no lost rows", rows == {("a/a", 1), ("b/b", 9), ("c/c", 7)})

    # 6. an unrecognised flag must refuse, not quietly run a live tick.
    #    Point a broken config at it too: if the guard ever regresses, the run would
    #    fall through and exit 2 for the WRONG reason, so assert on the message.
    open(cfg_path, "w").write("{ broken")
    r = run(["--nonsense"], env)
    check("unknown flag: refuses with exit 2",
          r.returncode == 2 and "unknown option" in (r.stdout + r.stderr))
    check("unknown flag: does not run the tick",
          "heartbeat" not in (r.stdout + r.stderr))

    # 7. --help prints usage and exits 0 even when the config is unreadable
    r = run(["--help"], env)
    check("--help: exit 0 + usage, no config read",
          r.returncode == 0 and "--digest" in r.stdout and "heartbeat" not in r.stdout)

    # 8. emoji labels must not crash the tick when stdout is a legacy code page
    #    (Windows / redirected output). Stub snapshot so #1 gains an emoji label.
    emoji_label = "\U0001F41B bug"
    json.dump({"authors": ["me"], "grave_days": 3, "alert_cmd": "", "prs": [
        {"repo": "o/r", "number": 1},
        {"repo": "o/r", "number": 2},
    ]}, open(cfg_path, "w"))
    os.makedirs(state, exist_ok=True)
    base_snap = {
        "kind": "pr", "state": "open", "merged": False, "head_sha": "abc",
        "title": "t", "created_at": iso(20), "labels": ["plain"],
        "issue_comments": [], "review_comments": [], "reviews": [],
        "ci_checks": {}, "_health": "ok",
    }
    for n in (1, 2):
        json.dump(base_snap, open(os.path.join(state, "o__r-%d.json" % n), "w"))
    driver = os.path.join(tmp, "tick_emoji.py")
    open(driver, "w").write("""
import sys
sys.path.insert(0, %r)
import pr_watch as pw
EMOJI = %r

def fake_snapshot(repo, number):
    # Keep "plain" and add the emoji so the tick emits one "label added" event.
    labels = sorted([EMOJI, "plain"]) if number == 1 else ["plain"]
    return {
        "kind": "pr", "state": "open", "merged": False, "head_sha": "abc",
        "title": "t", "created_at": "2020-01-01T00:00:00Z",
        "labels": labels,
        "issue_comments": [], "review_comments": [], "reviews": [],
        "ci_checks": {},
    }

pw.snapshot = fake_snapshot
pw.cmd_sync = lambda *a, **k: 0
sys.argv = ["pr_watch.py"]
raise SystemExit(pw.main())
""" % (HERE, emoji_label))
    env_cp = dict(env, PYTHONIOENCODING="cp1252")
    r = subprocess.run([sys.executable, driver], capture_output=True, env=env_cp,
                       cwd=tempfile.gettempdir())
    out = (r.stdout or b"").decode("cp1252", errors="replace")
    err = (r.stderr or b"").decode("cp1252", errors="replace")
    snap1 = json.load(open(os.path.join(state, "o__r-1.json")))
    check("cp1252 emoji tick: exit 0 + heartbeat visits both",
          r.returncode == 0 and "heartbeat ok prs=2/2 events=1" in out
          and "UnicodeEncodeError" not in err)
    check("cp1252 emoji tick: snapshot saved with new label",
          emoji_label in snap1.get("labels", []))

    # 9. Autodiscovery is offline here: canned gh output, never a live query.
    pr_row = {"repository": {"nameWithOwner": "o/r"}, "number": 1}
    issue_row = {"repository": {"nameWithOwner": "o/r"}, "number": 2}
    responses = {"prs": [pr_row], "issues": [issue_row]}
    calls = []

    def fake_search(args, **kwargs):
        kind = args[2]
        calls.append((args[args.index("--author") + 1], kind))
        response = responses[kind]
        if isinstance(response, Exception):
            raise response
        return subprocess.CompletedProcess(args, 0, json.dumps(response), "")

    def sync_case(options=None, dry=False):
        cfg = {"authors": ["me"], "prs": []}
        cfg.update(options or {})
        json.dump(cfg, open(cfg_path, "w"))
        before = open(cfg_path, "rb").read()
        calls.clear()
        output = io.StringIO()
        with patch.object(pw.subprocess, "run", side_effect=fake_search), redirect_stdout(output):
            count = pw.cmd_sync(cfg, cfg_path, dry=dry)
        after = open(cfg_path, "rb").read()
        return count, json.loads(after), output.getvalue(), before == after

    for options in ({}, {"sync_issues": False}):
        count, saved, output, unchanged = sync_case(options)
        check("sync: PR-only when sync_issues is %s" % options.get("sync_issues", "absent"),
              count == 1 and calls == [("me", "prs")]
              and [p["number"] for p in saved["prs"]] == [1])

    count, saved, output, unchanged = sync_case({"sync_issues": True, "authors": ["me", "other"]})
    check("sync: opt-in queries both kinds for each author and dedupes",
          count == 2 and calls == [("me", "prs"), ("me", "issues"),
                                   ("other", "prs"), ("other", "issues")]
          and [(p["repo"], p["number"], p["by"]) for p in saved["prs"]]
          == [("o/r", 1, "autodiscover"), ("o/r", 2, "autodiscover")])
    check("sync: below-limit results do not warn", "truncated" not in output)

    count, saved, output, unchanged = sync_case({
        "sync_issues": True, "prs": [{"repo": "o/r", "number": 1, "note": "keep"}]})
    check("sync: existing position is preserved without duplication",
          count == 1 and len(saved["prs"]) == 2 and saved["prs"][0]["note"] == "keep")
    count, saved, output, unchanged = sync_case({"sync_issues": True}, dry=True)
    check("sync: dry-run previews PRs and issues without saving",
          count == 2 and unchanged and saved["prs"] == []
          and "o/r#1" in output and "o/r#2" in output)

    for kind in ("prs", "issues"):
        responses = {"prs": [], "issues": []}
        responses[kind] = [{"repository": {"nameWithOwner": "o/r"}, "number": n}
                           for n in range(1, 101)]
        count, saved, output, unchanged = sync_case({"sync_issues": True})
        check("sync: capped %s query warns and keeps results" % kind,
              count == 100 and len(saved["prs"]) == 100
              and kind in output and "100" in output and "truncated" in output)

    responses = {"prs": [pr_row], "issues": RuntimeError("query unavailable")}
    count, saved, output, unchanged = sync_case({"sync_issues": True})
    check("sync: a failed issue query keeps PR results and names the failure",
          count == 1 and len(saved["prs"]) == 1
          and "issues" in output and "query unavailable" in output)
    responses["prs"] = RuntimeError("query unavailable")
    count, saved, output, unchanged = sync_case({"sync_issues": True})
    check("sync: all queries failing leaves the ledger unverified",
          count == -1 and unchanged and "NOT verified" in output)

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d checks, %d failed" % (total[0], len(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
