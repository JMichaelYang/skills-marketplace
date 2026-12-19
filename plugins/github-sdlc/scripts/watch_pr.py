#!/usr/bin/env python3
import argparse
import json
import os
import re
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sdlc_state

FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
VIEW_FIELDS = "state,mergeable,reviews,comments,statusCheckRollup"
MAX_BACKOFF = 300
REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
PR_RE = re.compile(rf"^(?:https?://github\.com/({REPO})/pull/(\d+)(?:[/?#].*)?|({REPO})#(\d+))$")


def gh(*args):
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit("gh not found on PATH")
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout or "null")


def parse_ref(text):
    m = PR_RE.match(text.strip())
    if not m:
        return None
    if m.group(1):
        return m.group(1), int(m.group(2))
    return m.group(3), int(m.group(4))


def cursor_path(repo, number):
    owner, name = repo.split("/")
    return os.path.join(sdlc_state.home(), "watch", owner, name, f"pr-{number}.json")


def one_line(text):
    return " ".join((text or "").split())


def login(item):
    return (item.get("author") or {}).get("login") or "unknown"


def is_own(item, own):
    if str(item.get("id")) in own:
        return True
    return item.get("databaseId") is not None and str(item["databaseId"]) in own


def items(view, own):
    for review in view.get("reviews") or []:
        if review.get("state") == "PENDING" or is_own(review, own):
            continue
        yield f"review:{review['id']}", f"review {review.get('state')} by {login(review)}: {one_line(review.get('body'))}"
    for comment in view.get("comments") or []:
        if is_own(comment, own):
            continue
        yield f"comment:{comment['id']}", f"comment by {login(comment)}: {one_line(comment.get('body'))}"
    for check in view.get("statusCheckRollup") or []:
        name = check.get("name") or check.get("context") or "unknown"
        outcome = check.get("conclusion") or check.get("state") or ""
        if outcome.upper() in FAILED_CONCLUSIONS:
            run = check.get("detailsUrl") or check.get("targetUrl") or check.get("startedAt") or ""
            yield f"ci:{name}:{run}", f"ci_failed {name}"


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sdlc_state.write(path, state)


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def view_pr(repo, number):
    return gh("pr", "view", str(number), "-R", repo, "--json", VIEW_FIELDS)


def fresh(ref, view, own):
    return {
        "pr": ref,
        "seen": sorted(key for key, _ in items(view, set(own))),
        "conflicting": view.get("mergeable") == "CONFLICTING",
        "own": sorted(own),
    }


def poll(repo, number, path):
    ref = f"{repo}#{number}"
    view = view_pr(repo, number)
    state = load(path)
    baseline = state is None or state.get("pr") != ref
    if baseline:
        state = {"pr": ref, "seen": [], "conflicting": False, "own": (state or {}).get("own", [])}
    own = set(state.get("own") or [])
    seen = set(state["seen"])
    events = []
    for key, line in items(view, own):
        if key not in seen:
            seen.add(key)
            events.append(line)
    pr_state = view.get("state")
    mergeable = view.get("mergeable")
    if pr_state == "OPEN" and mergeable == "CONFLICTING" and not state["conflicting"]:
        events.append("conflicting")
    if mergeable in ("CONFLICTING", "MERGEABLE"):
        state["conflicting"] = mergeable == "CONFLICTING"
    state["seen"] = sorted(seen)
    state["own"] = sorted(own)
    if baseline:
        events = []
    done = pr_state in ("MERGED", "CLOSED")
    if done:
        events.append(pr_state.lower())
    for line in events:
        print(line)
    sys.stdout.flush()
    if done:
        remove(path)
    else:
        save(path, state)
    return events


def add_own(repo, number, path, ids):
    ref = f"{repo}#{number}"
    state = load(path)
    if state is None or state.get("pr") != ref:
        try:
            view = view_pr(repo, number)
        except (RuntimeError, json.JSONDecodeError) as e:
            sys.exit(str(e))
        state = fresh(ref, view, (state or {}).get("own", []))
    state["own"] = sorted(set(state.get("own") or []) | set(ids))
    save(path, state)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Wait for new events on a PR.")
    parser.add_argument("pr", help="owner/repo#n or https://github.com/owner/repo/pull/n")
    parser.add_argument("ids", nargs="*", help="with --own, review or comment IDs the session posted")
    parser.add_argument("--own", action="store_true", help="record IDs to never report, then exit")
    parser.add_argument("--interval", type=float, default=15, help="seconds between polls (default 15)")
    args = parser.parse_args()
    parsed = parse_ref(args.pr)
    if not parsed:
        parser.error(f"not a PR ref: {args.pr}")
    repo, number = parsed
    path = cursor_path(repo, number)
    if args.own:
        if not args.ids:
            parser.error("--own needs at least one ID")
        return add_own(repo, number, path, args.ids)
    if args.ids:
        parser.error("IDs are only accepted with --own")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    max_delay = max(MAX_BACKOFF, args.interval)
    delay = args.interval
    while True:
        try:
            if poll(repo, number, path):
                return 0
            delay = args.interval
        except (RuntimeError, json.JSONDecodeError) as e:
            delay = min(delay * 2, max_delay)
            print(f"{e}; retrying in {delay:g}s", file=sys.stderr)
        time.sleep(delay)


if __name__ == "__main__":
    sys.exit(main())
