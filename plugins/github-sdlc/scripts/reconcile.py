import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sdlc_github
import sdlc_state

ACTIVE = ("running", "pr_open")
MAX_BACKOFF = 1800
LINKED = "closedByPullRequestsReferences(first: 10, includeClosedPrs: true) { nodes { number state mergedAt repository { nameWithOwner } } }"


class Transient(Exception):
    pass


def parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def build_query(items):
    repos = {}
    for key, item in items.items():
        slug, n = sdlc_github.split(key)
        repos.setdefault(slug, {"issues": set(), "prs": set()})["issues"].add(n)
        for pr in item.get("prs") or []:
            pr_slug, pr_n = sdlc_github.split(sdlc_github.pr_ref(pr))
            repos.setdefault(pr_slug, {"issues": set(), "prs": set()})["prs"].add(pr_n)
    aliases = {}
    parts = []
    for i, slug in enumerate(sorted(repos)):
        aliases[slug] = f"r{i}"
        owner, name = slug.split("/", 1)
        fields = [f"i{n}: issue(number: {n}) {{ {LINKED} }}" for n in sorted(repos[slug]["issues"])]
        fields += [f"p{n}: pullRequest(number: {n}) {{ state mergedAt }}" for n in sorted(repos[slug]["prs"])]
        parts.append(f'r{i}: repository(owner: "{owner}", name: "{name}") {{ {" ".join(fields)} }}')
    return "{ " + " ".join(parts) + " }", aliases


def graphql(text):
    cmd = ["gh", "api", "graphql", "-f", f"query={text}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise Transient("gh not found on PATH")
    try:
        body = json.loads(out.stdout or "null")
    except ValueError:
        body = None
    data = body.get("data") if isinstance(body, dict) else None
    errors = body.get("errors") or [] if isinstance(body, dict) else []
    if not isinstance(data, dict) or any(e.get("type") != "NOT_FOUND" for e in errors):
        raise Transient(f"gh api graphql failed: {out.stderr.strip() or out.stdout.strip()}")
    for e in errors:
        print(f"reconcile: {e.get('message')}", file=sys.stderr)
    return data


def merge_times(items):
    text, aliases = build_query(items)
    data = graphql(text)
    times = {}
    for key, item in items.items():
        slug, n = sdlc_github.split(key)
        issue = (data.get(aliases[slug]) or {}).get(f"i{n}") or {}
        found = [node.get("mergedAt") for node in ((issue.get("closedByPullRequestsReferences") or {}).get("nodes") or [])]
        for pr in item.get("prs") or []:
            pr_slug, pr_n = sdlc_github.split(sdlc_github.pr_ref(pr))
            found.append(((data.get(aliases[pr_slug]) or {}).get(f"p{pr_n}") or {}).get("mergedAt"))
        found = [t for t in found if t]
        if found:
            times[key] = max(found, key=parse_time)
    return times


def agents():
    try:
        return json.loads(sdlc_state.run(["claude", "agents", "--json"]) or "null") or []
    except sdlc_state.Fail as e:
        raise Transient(str(e))
    except ValueError as e:
        raise Transient(f"claude agents returned invalid JSON: {e}")


def alive(session, found):
    sid = session.get("id")
    if sid:
        return any(a.get("id") == sid or str(a.get("sessionId") or "").startswith(sid) for a in found)
    return any(a.get("name") == session.get("name") for a in found)


def locks_log():
    return os.path.join(sdlc_state.home(), "locks.log")


def log_size():
    try:
        return os.path.getsize(locks_log())
    except FileNotFoundError:
        return 0


def takeovers(offset):
    try:
        with open(locks_log(), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() < offset:
                offset = 0
            fh.seek(offset)
            chunk = fh.read()
    except FileNotFoundError:
        return [], 0
    end = chunk.rfind(b"\n") + 1
    events = []
    for line in chunk[:end].splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") == "takeover":
            events.append(f"lock_takeover {entry.get('lock') or 'unknown'}")
    return events, offset + end


def check(path, grace, side):
    items = sdlc_state.load(path)["issues"]
    if all(v.get("status") in sdlc_state.FINISHED for v in items.values()):
        return ["all_done"], [], side["locks_offset"]
    pending = {k: v for k, v in items.items() if v.get("status") not in sdlc_state.FINISHED}
    try:
        times = merge_times(pending)
    except sdlc_github.GitHubError as e:
        raise Transient(str(e))
    watched = {k: v for k, v in pending.items() if k not in times and v.get("status") in ACTIVE and v.get("session")}
    found = agents() if watched else []
    now = datetime.datetime.now(datetime.timezone.utc)
    events = []
    for key in sorted(pending, key=sdlc_github.split):
        if key in times:
            if (now - parse_time(times[key])).total_seconds() >= grace:
                events.append(f"unreported_merge {key} {times[key]}")
        elif key in watched and not alive(watched[key]["session"], found):
            session = watched[key]["session"]
            events.append(f"dead_session {key} {session.get('name') or session.get('id')}")
    locks, offset = takeovers(side["locks_offset"])
    return [e for e in events if e not in side["reported"]], locks, offset


def main():
    p = argparse.ArgumentParser(
        prog="reconcile.py",
        description="Report coordinator anomalies: unreported_merge, dead_session, lock_takeover or all_done.",
    )
    p.add_argument("state", help="coordinator name or path to its state file")
    p.add_argument("--until-anomaly", action="store_true", help="poll until something new needs the coordinator")
    p.add_argument("--interval", type=float, default=300, help="seconds between polls (default 300)")
    p.add_argument("--grace", type=float, default=600, help="seconds a merge may stay uncleaned (default 600)")
    args = p.parse_args()
    if args.interval <= 0:
        p.error("--interval must be positive")
    if args.grace < 0:
        p.error("--grace must not be negative")
    try:
        for tool in ("gh", "claude"):
            if not shutil.which(tool):
                raise sdlc_state.Fail(f"{tool} not found on PATH")
        path = sdlc_state.resolve(args.state)
        sdlc_state.load(path)
        side_path = os.path.join(os.path.dirname(path), "reconcile.json")
        try:
            with open(side_path) as fh:
                side = json.load(fh)
            fresh = False
        except FileNotFoundError:
            side = {"reported": [], "locks_offset": log_size()}
            fresh = True
        delay = args.interval
        while True:
            try:
                events, locks, offset = check(path, args.grace, side)
                delay = args.interval
            except Transient as e:
                if not args.until_anomaly:
                    raise sdlc_state.Fail(str(e))
                delay = min(delay * 2, max(MAX_BACKOFF, args.interval))
                print(f"{e}; retrying in {delay:g}s", file=sys.stderr)
                time.sleep(delay)
                continue
            events += locks
            if args.until_anomaly:
                side["reported"] += [e for e in events if e != "all_done" and not e.startswith("lock_takeover ")]
                moved = offset != side["locks_offset"]
                side["locks_offset"] = offset
                if events or moved or fresh:
                    sdlc_state.write(side_path, side)
                    fresh = False
            for line in events:
                print(line)
            sys.stdout.flush()
            if events or not args.until_anomaly:
                return 0
            time.sleep(delay)
    except (sdlc_state.Fail, sdlc_github.GitHubError, ValueError, KeyError) as e:
        print(f"reconcile: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
