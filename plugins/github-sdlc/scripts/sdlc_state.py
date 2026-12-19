import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sdlc_github

STATUSES = ("waiting", "running", "pr_open", "merged", "cleaned", "dropped")
DONE = ("merged", "cleaned")
FINISHED = DONE + ("dropped",)
FIELDS = ("blockers", "session", "id", "status", "verify", "notes")
APPENDABLE = ("blockers", "notes")
VERSION = 2
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
MIN_STALE = 60
SLUG = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
BLOCKER = rf"(?:https?://github\.com/{SLUG}/issues/\d+/?|(?:{SLUG})?#\d+)"
BLOCKED_RE = re.compile(rf"blocked by\s+((?:{BLOCKER}(?:\s*(?:,|and|&)\s*)?)+)", re.I)
REF_RE = re.compile(rf"^(?:https?://github\.com/({SLUG})/issues/(\d+)/?|({SLUG})#(\d+)|#?(\d+))$")


class Fail(Exception):
    pass


def run(cmd, cwd=None):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError:
        raise Fail(f"{cmd[0]} not found on PATH")
    if out.returncode:
        raise Fail(f"{' '.join(cmd)} failed: {out.stderr.strip()}")
    return out.stdout


def home():
    return os.path.abspath(os.path.expanduser(os.environ.get("GITHUB_SDLC_HOME") or "~/.config/github-sdlc"))


def coordinators():
    return os.path.join(home(), "coordinators")


def state_path(name):
    return os.path.join(coordinators(), name, "state.json")


def check_name(name):
    if not NAME_RE.match(name):
        raise Fail(f"invalid coordinator name: {name}")
    return name


def resolve(arg):
    if arg and (os.sep in arg or arg.endswith(".json")):
        return os.path.abspath(arg)
    if arg:
        return state_path(check_name(arg))
    d = coordinators()
    found = sorted(f for f in os.listdir(d) if os.path.isfile(state_path(f))) if os.path.isdir(d) else []
    if len(found) == 1:
        return state_path(found[0])
    if not found:
        raise Fail(f"no coordinator in {d}; run init first")
    raise Fail("several coordinators, pass --state: " + ", ".join(found))


def format_ref(slug, n):
    return f"{slug}#{n}"


def split_ref(ref):
    slug, n = ref.rsplit("#", 1)
    return slug, int(n)


def cwd_repo():
    try:
        return json.loads(run(["gh", "repo", "view", "--json", "nameWithOwner"]))["nameWithOwner"]
    except (Fail, ValueError, KeyError):
        return None


def parse_ref(text, repos=(), default=None):
    m = REF_RE.match(str(text).strip())
    if not m:
        raise Fail(f"not an issue ref: {text}")
    if m.group(1):
        return m.group(1), int(m.group(2))
    if m.group(3):
        return m.group(3), int(m.group(4))
    n = int(m.group(5))
    if default:
        return default, n
    if len(repos) == 1:
        return next(iter(repos)), n
    here = cwd_repo()
    if here and (not repos or here in repos):
        return here, n
    choices = ", ".join(sorted(repos)) or "none"
    raise Fail(f"#{n} is ambiguous; name its repo as owner/repo#{n} (repos: {choices})")


def ref(text, repos=(), default=None):
    return format_ref(*parse_ref(text, repos, default))


def shown(key, repos):
    slug, n = split_ref(key)
    return f"#{n}" if list(repos) == [slug] else key


def repo_info(path, rules):
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(path):
        raise Fail(f"no directory at {path}")
    info = json.loads(run(["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef"], cwd=path))
    branch = (info.get("defaultBranchRef") or {}).get("name")
    return info["nameWithOwner"], {"path": path, "default_branch": branch, "rules": rules}


def read_rules(arg):
    if arg == "-":
        return sys.stdin.read()
    if arg:
        with open(arg) as fh:
            return fh.read()
    return None


def tracked_refs(texts, repos):
    refs = unique(ref(t, repos) for t in texts)
    for r in refs:
        slug = split_ref(r)[0]
        if slug not in repos:
            raise Fail(f"{r}: {slug} is not a repo of this coordinator; run repo add first")
    return refs


@contextlib.contextmanager
def locked(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise Fail(f"no state at {path}; run init first")


def write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime(STAMP)


def log_path(path):
    return os.path.join(os.path.dirname(path), "log.jsonl")


def append_log(path, event):
    with open(log_path(path), "a") as fh:
        fh.write(json.dumps({"at": now(), "event": event}) + "\n")


def read_log(path):
    entries = []
    try:
        with open(log_path(path)) as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    entry = json.loads(line)
                    if isinstance(entry, dict):
                        entries.append(entry)
    except FileNotFoundError:
        pass
    return entries


def update(path, event, change):
    with locked(path):
        data = load(path)
        change(data)
        write(path, data)
        append_log(path, event)


def number(text):
    raw = str(text).lstrip("#")
    if not raw.isdigit():
        raise Fail(f"not an issue number: {text}")
    return int(raw)


def blockers_in(body, slug):
    found = []
    for match in BLOCKED_RE.finditer(body or ""):
        for item in re.findall(BLOCKER, match.group(1)):
            r = ref(item, default=slug)
            if r not in found:
                found.append(r)
    return found


def view(key, fields):
    slug, n = split_ref(key)
    return json.loads(run(["gh", "issue", "view", str(n), "-R", slug, "--json", fields]))


def fetch(refs, known):
    tracked = set(known) | set(refs)
    open_cache = {}
    entries = {}
    for n in refs:
        issue = view(n, "number,title,body,blockedBy")
        native = []
        for node in issue["blockedBy"]["nodes"]:
            b = format_ref(node["repository"]["nameWithOwner"], node["number"])
            open_cache.setdefault(b, node.get("state") == "OPEN")
            native.append(b)
        blockers = []
        for b in unique(native + blockers_in(issue.get("body"), split_ref(n)[0])):
            if b == n:
                continue
            if b not in tracked:
                if b not in open_cache:
                    open_cache[b] = view(b, "state").get("state") == "OPEN"
                if not open_cache[b]:
                    continue
            blockers.append(b)
        entries[n] = {
            "title": issue.get("title", ""),
            "status": "waiting",
            "blockers": blockers,
            "session": None,
            "prs": [],
            "verify": None,
            "notes": [],
        }
    return entries


def unique(numbers):
    out = []
    for n in numbers:
        if n not in out:
            out.append(n)
    return out


def cmd_init(args):
    name = check_name(args.coordinator)
    path = state_path(name)
    if os.path.exists(path):
        raise Fail(f"state already exists at {path}")
    rules = read_rules(args.rules_file) or ""
    repos = dict(repo_info(p, rules) for p in args.repo)
    refs = tracked_refs(args.issues, repos)
    issues = fetch(refs, [])
    with locked(path):
        if os.path.exists(path):
            raise Fail(f"state already exists at {path}")
        write(path, {
            "version": VERSION,
            "coordinator": name,
            "repos": repos,
            "issues": issues,
        })
        append_log(path, "init " + " ".join(refs))
    print(path)


def cmd_repo_add(args):
    path = resolve(args.state)
    rules = read_rules(args.rules_file)
    slug, entry = repo_info(args.path, rules)

    def change(data):
        old = data["repos"].get(slug) or {}
        if entry["rules"] is None:
            entry["rules"] = old.get("rules", "")
        data["repos"][slug] = entry

    update(path, f"repo add {slug} {entry['path']}", change)
    print(slug)


def cmd_add(args):
    path = resolve(args.state)
    data = load(path)
    refs = tracked_refs(args.issues, data["repos"])
    existing = list(data["issues"])
    entries = fetch([r for r in refs if r not in existing], existing)
    added = []

    def change(data):
        for key, entry in entries.items():
            if key not in data["issues"]:
                data["issues"][key] = entry
                added.append(key)

    update(path, "add " + " ".join(refs), change)
    for r in refs:
        if r not in added:
            print(f"{r} already tracked", file=sys.stderr)


def parse_pair(pair, repos, slug):
    if "=" not in pair:
        raise Fail(f"expected k=v or k+=v: {pair}")
    key, value = pair.split("=", 1)
    append = key.endswith("+")
    key = key.rstrip("+")
    if key not in FIELDS:
        raise Fail(f"unknown field {key}; expected one of {', '.join(FIELDS)}")
    if append and key not in APPENDABLE:
        raise Fail(f"+= only works for {', '.join(APPENDABLE)}")
    if key == "blockers":
        value = unique(ref(b, repos, slug) for b in re.split(r"[\s,]+", value) if b)
    elif key == "status" and value not in STATUSES:
        raise Fail(f"unknown status {value}; expected one of {', '.join(STATUSES)}")
    elif key == "notes":
        value = [value] if value else []
    elif value == "":
        value = None
    return key, value, append


def cmd_set(args):
    path = resolve(args.state)
    repos = load(path)["repos"]
    n = ref(args.issue, repos)
    pairs = [parse_pair(p, repos, split_ref(n)[0]) for p in args.pairs]

    def change(data):
        issue = data["issues"].get(n)
        if issue is None:
            raise Fail(f"{n} is not tracked; add it first")
        for key, value, append in pairs:
            if key in ("session", "id"):
                session = dict(issue.get("session") or {"name": None, "id": None})
                session["name" if key == "session" else "id"] = value
                issue["session"] = session if session["name"] or session["id"] else None
            elif not append:
                issue[key] = value
            elif key == "blockers":
                issue[key] = unique(issue[key] + value)
            else:
                issue[key] = issue[key] + value

    update(path, f"set {n} " + " ".join(args.pairs), change)


def cmd_get(args):
    data = load(resolve(args.state))
    if args.issue is None:
        out = data
    else:
        n = ref(args.issue, data["repos"])
        if n not in data["issues"]:
            raise Fail(f"{n} is not tracked")
        out = dict(ref=n, **data["issues"][n])
    json.dump(out, sys.stdout, indent=2)
    print()


def github(fn, *args):
    try:
        return fn(*args)
    except sdlc_github.GitHubError as e:
        raise Fail(str(e))


def cmd_pr_add(args):
    path = resolve(args.state)
    n = ref(args.item, load(path)["repos"])
    pr = github(sdlc_github.pr_ref, args.pr)

    def change(data):
        issue = data["issues"].get(n)
        if issue is None:
            raise Fail(f"{n} is not tracked; add it first")
        issue["prs"] = unique((issue.get("prs") or []) + [pr])

    update(path, f"pr add {n} {pr}", change)


def cmd_prs(args):
    if args.ref and args.item:
        raise Fail("pass an item or --ref, not both")
    if args.ref:
        key, recorded = ref(args.ref), []
    elif args.item:
        data = load(resolve(args.state))
        key = ref(args.item, data["repos"])
        if key not in data["issues"]:
            raise Fail(f"{key} is not tracked; pass --ref to look it up anyway")
        recorded = data["issues"][key].get("prs") or []
    else:
        raise Fail("pass an item or --ref")
    prs = github(sdlc_github.find_prs, key, recorded)
    if not prs:
        raise Fail(f"no PR found for {key}")
    for pr in prs:
        print(sdlc_github.pr_url(pr))


def cmd_unblocked(args):
    issues = load(resolve(args.state))["issues"]
    for n in sorted((k for k, v in issues.items() if is_ready(issues, v)), key=split_ref):
        print(n)


def is_ready(issues, v):
    return v["status"] == "waiting" and all(
        issues.get(b, {}).get("status") in DONE for b in v["blockers"]
    )


def label(issues, n, repos):
    v = issues[n]
    text = f"{shown(n, repos)} {v.get('title', '')}".rstrip()
    if v["status"] in DONE:
        return f"{text} ✅"
    if v["status"] == "dropped":
        return f"{text} ✖ dropped"
    if is_ready(issues, v):
        return f"{text} ◄ ready"
    return f"{text} ({v['status']})"


def graph(issues, repos, keys=None):
    keys = sorted(issues if keys is None else keys, key=split_ref)
    tracked = {k: [b for b in issues[k]["blockers"] if b in keys] for k in keys}
    depth = {}

    def level(k, seen=()):
        if k not in depth:
            parents = [p for p in tracked[k] if p not in seen]
            depth[k] = 1 + max((level(p, seen + (k,)) for p in parents), default=-1)
        return depth[k]

    parent = {}
    for k in keys:
        if tracked[k]:
            parent[k] = max(tracked[k], key=lambda p: (level(p), split_ref(p)))
    children = {k: [c for c in keys if parent.get(c) == k] for k in keys}
    lines = []
    placed = set()

    def walk(k, prefix, branch, last, under=None):
        placed.add(k)
        others = [shown(p, repos) for p in issues[k]["blockers"] if p in issues and p != under]
        extra = f" ◄ {'also ' if under else ''}{', '.join(others)}" if others else ""
        lines.append(prefix + branch + label(issues, k, repos) + extra)
        pad = prefix + ("" if not branch else "    " if last else "│   ")
        kids = [c for c in children[k] if c not in placed]
        for i, c in enumerate(kids):
            end = i == len(kids) - 1
            walk(c, pad, "└─► " if end else "├─► ", end, k)

    for k in keys:
        if k not in parent:
            walk(k, "", "", True)
    for k in keys:
        if k not in placed:
            walk(k, "", "", True)
    return lines


def cell(value):
    if value is None or value == "":
        return "-"
    return str(value).replace("|", "\\|").replace("\n", " ")


def by_repo(issues, repos):
    keys = sorted(issues, key=split_ref)
    slugs = unique(list(repos) + [split_ref(k)[0] for k in keys])
    return [(slug, [k for k in keys if split_ref(k)[0] == slug]) for slug in slugs]


def queued(entry):
    if isinstance(entry, dict):
        who = entry.get("session") or entry.get("holder") or "?"
        return f"{who} (#{entry['issue']})" if entry.get("issue") else str(who)
    return str(entry)


def holding(lock):
    holder, session = lock.get("holder"), lock.get("session")
    who = str(holder or session or "free")
    if holder and session and str(session) != str(holder):
        who += f" ({session})"
    return who


def locks_path():
    return os.path.join(home(), "locks.json")


def load_locks():
    path = locks_path()
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        raise Fail(f"cannot read {path}: {e}")


def cmd_show(args):
    data = load(resolve(args.state))
    issues = data["issues"]
    repos = data["repos"]
    locks = load_locks()
    groups = by_repo(issues, repos)
    print(f"Coordinator: {data.get('coordinator', '?')}")
    for slug, keys in groups:
        if len(groups) > 1:
            print()
            print(f"### {slug}")
        print()
        print("```")
        print("\n".join(graph(issues, repos, keys)) if keys else "(no issues)")
        print("```")
        if not keys:
            continue
        print()
        print("| Issue | Session | Status | PR | Verify |")
        print("|---|---|---|---|---|")
        for k in keys:
            v = issues[k]
            session = (v.get("session") or {}).get("name")
            prs = ", ".join(shown(p, repos) for p in v.get("prs") or [])
            print(f"| {cell(shown(k, repos))} | {cell(session)} | {cell(v['status'])} | {cell(prs)} | {cell(v.get('verify'))} |")
    if locks:
        print()
        print("| Lock | Holder | Since | Queue | Note |")
        print("|---|---|---|---|---|")
        for name in sorted(locks):
            lock = locks[name] or {}
            queue = ", ".join(queued(q) for q in lock.get("queue") or []) or "-"
            print(f"| {cell(name)} | {cell(holding(lock))} | {cell(lock.get('since'))} | {cell(queue)} | {cell(lock.get('note'))} |")


def cmd_log(args):
    path = resolve(args.state)
    pattern = None
    if args.item:
        pattern = re.compile(re.escape(ref(args.item, load(path)["repos"])) + r"(?!\d)")
    for entry in read_log(path):
        if pattern is None or pattern.search(entry.get("event", "")):
            print(f"{entry.get('at', '?')} {entry.get('event', '')}")


def cmd_list(args):
    d = coordinators()
    names = sorted(f for f in os.listdir(d) if os.path.isfile(state_path(f))) if os.path.isdir(d) else []
    if not names:
        print(f"no coordinators in {d}")
    for name in names:
        path = state_path(name)
        try:
            data = load(path)
            entries = read_log(path)
        except ValueError as e:
            print(f"{name}: unreadable ({e})")
            continue
        statuses = [v.get("status") for v in data.get("issues", {}).values()]
        counts = ", ".join(f"{statuses.count(s)} {s}" for s in STATUSES if s in statuses) or "no issues"
        repos = ", ".join(data.get("repos") or {}) or "no repos"
        last = entries[-1].get("at", "?") if entries else "-"
        print(f"{name}: {repos}; {counts}; last {last}")


def cmd_archive(args):
    name = check_name(args.name)
    src = os.path.join(coordinators(), name)
    dst = os.path.join(home(), "archive", name)
    if not os.path.isdir(src):
        raise Fail(f"no coordinator named {name} in {coordinators()}")
    if os.path.exists(dst):
        raise Fail(f"{dst} already exists")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with locked(state_path(name)):
        shutil.move(src, dst)
    print(dst)


def check_lock(name):
    if not NAME_RE.match(name):
        raise Fail(f"invalid lock name: {name}")
    return name


def stamp(text):
    try:
        return datetime.datetime.strptime(text, STAMP).replace(tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def alive_sessions():
    try:
        out = subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, timeout=60)
        agents = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        agents = None
    if not isinstance(agents, list):
        return None
    return {str(a[k]) for a in agents if isinstance(a, dict) for k in ("name", "id", "sessionId") if a.get(k)}


def log_lock(entry):
    os.makedirs(home(), exist_ok=True)
    with open(os.path.join(home(), "locks.log"), "a") as fh:
        fh.write(json.dumps(dict(at=now(), **entry)) + "\n")


def reap(name, lock, me, alive, max_hold, t):
    held = lock.get("session")
    if held and held != me:
        if alive is not None and held not in alive:
            reason = "missing from claude agents"
        elif t - stamp(lock.get("since")) > max_hold:
            reason = f"held past {max_hold / 60:g}m"
        else:
            reason = None
        if reason:
            log_lock({"lock": name, "event": "takeover", "from": held, "holder": lock.get("holder"), "by": me, "reason": reason})
            print(f"took over {name} from {held}: {reason}", file=sys.stderr)
            lock.update(holder=None, session=None, since=None, note=f"taken over from {held}: {reason}")
    lock["queue"] = [
        q for q in lock.get("queue") or []
        if q.get("session") == me
        or not (
            (alive is not None and q.get("session") not in alive)
            or t - stamp(q.get("seen")) > max(MIN_STALE, 3 * float(q.get("poll") or 0))
        )
    ]


def leave(path, name, me):
    with locked(path):
        locks = load_locks()
        lock = locks.get(name)
        if lock:
            lock["queue"] = [q for q in lock.get("queue") or [] if q.get("session") != me]
            write(path, locks)


def interrupt(signum, frame):
    raise KeyboardInterrupt


def cmd_lock_acquire(args):
    name = check_lock(args.name)
    if args.poll <= 0 or args.max_hold <= 0:
        raise Fail("--poll and --max-hold must be positive")
    path = locks_path()
    me = args.session
    issue = number(args.issue) if args.issue else None
    signal.signal(signal.SIGTERM, interrupt)
    try:
        while True:
            alive = alive_sessions()
            with locked(path):
                locks = load_locks()
                lock = locks.setdefault(name, {"holder": None, "session": None, "since": None, "note": None, "queue": []})
                reap(name, lock, me, alive, args.max_hold * 60, time.time())
                queue = lock["queue"]
                mine = next((q for q in queue if q.get("session") == me), None)
                got = lock["session"] == me
                if not got and lock["session"] is None and (not queue or queue[0] is mine):
                    lock.update(holder=f"#{issue}" if issue else me, session=me, since=now())
                    if mine:
                        queue.remove(mine)
                    got = True
                elif not got and args.wait:
                    if mine is None:
                        mine = {"session": me, "issue": issue, "since": now()}
                        queue.append(mine)
                    mine.update(seen=now(), poll=args.poll)
                write(path, locks)
                state = dict(lock)
            if got:
                print(f"acquired {name}")
                if state.get("note"):
                    print(f"note: {state['note']}")
                return
            if not args.wait:
                holder = holding(state) if state.get("session") else "the queue"
                raise Fail(f"{name} is held by {holder}; pass --wait to queue")
            time.sleep(args.poll)
    except KeyboardInterrupt:
        leave(path, name, me)
        raise Fail(f"stopped waiting for {name}")


def cmd_lock_release(args):
    name = check_lock(args.name)
    path = locks_path()
    with locked(path):
        locks = load_locks()
        lock = locks.get(name)
        if not lock:
            raise Fail(f"no lock named {name}")
        if lock.get("session") == args.session:
            lock.update(holder=None, session=None, since=None, note=args.note or None)
        else:
            queue = lock.get("queue") or []
            lock["queue"] = [q for q in queue if q.get("session") != args.session]
            if len(lock["queue"]) == len(queue):
                raise Fail(f"{args.session} does not hold {name}")
        write(path, locks)


def cmd_lock_status(args):
    locks = load_locks()
    names = [check_lock(args.name)] if args.name else sorted(locks)
    t = time.time()
    for name in names:
        lock = locks.get(name)
        if lock is None:
            raise Fail(f"no lock named {name}")
        if lock.get("session"):
            print(f"{name}: held by {holding(lock)} since {lock.get('since')} ({(t - stamp(lock.get('since'))) / 60:.0f}m)")
        else:
            print(f"{name}: free")
        if lock.get("note"):
            print(f"  note: {lock['note']}")
        if lock.get("queue"):
            print("  queue: " + ", ".join(queued(q) for q in lock["queue"]))


def parser():
    state = argparse.ArgumentParser(add_help=False)
    state.add_argument("--state", help="coordinator name or path to its state file")
    p = argparse.ArgumentParser(prog="sdlc_state.py", description="Shared state for coordinated GitHub issues.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="create coordinators/<coordinator>/state.json from repos and issues")
    s.add_argument("coordinator")
    s.add_argument("--repo", nargs="+", default=["."], metavar="PATH", help="local checkouts the coordinator covers (default: .)")
    s.add_argument("--issues", nargs="+", required=True, metavar="REF")
    s.add_argument("--rules-file", help="file holding the rules text for these repos, or - for stdin")
    s.set_defaults(func=cmd_init)
    s = sub.add_parser("repo", help="repos the coordinator covers")
    rs = s.add_subparsers(dest="repo_cmd", required=True)
    s = rs.add_parser("add", parents=[state], help="add a repo by its local checkout, or update it")
    s.add_argument("path")
    s.add_argument("--rules-file", help="file holding the repo's rules text, or - for stdin")
    s.set_defaults(func=cmd_repo_add)
    s = sub.add_parser("add", parents=[state], help="track more issues")
    s.add_argument("issues", nargs="+")
    s.set_defaults(func=cmd_add)
    s = sub.add_parser("set", parents=[state], help="set k=v or append k+=v on an issue")
    s.add_argument("issue")
    s.add_argument("pairs", nargs="+", metavar="k=v")
    s.set_defaults(func=cmd_set)
    s = sub.add_parser("get", parents=[state], help="print an issue, or the whole state")
    s.add_argument("issue", nargs="?")
    s.set_defaults(func=cmd_get)
    s = sub.add_parser("pr", help="PRs recorded for an issue")
    ps = s.add_subparsers(dest="pr_cmd", required=True)
    s = ps.add_parser("add", parents=[state], help="record a PR for an issue")
    s.add_argument("item")
    s.add_argument("pr", help="PR URL or owner/repo#n")
    s.set_defaults(func=cmd_pr_add)
    s = sub.add_parser("prs", parents=[state], help="print an issue's PR URLs, open first then newest")
    s.add_argument("item", nargs="?")
    s.add_argument("--ref", metavar="REF", help="look up any issue, tracked or not")
    s.set_defaults(func=cmd_prs)
    s = sub.add_parser("unblocked", parents=[state], help="print waiting issues whose blockers merged")
    s.set_defaults(func=cmd_unblocked)
    s = sub.add_parser("show", parents=[state], help="print the dependency chart, status table and locks")
    s.set_defaults(func=cmd_show)
    s = sub.add_parser("log", parents=[state], help="print the coordinator's event log")
    s.add_argument("--item", metavar="REF", help="only events naming this issue")
    s.set_defaults(func=cmd_log)
    s = sub.add_parser("list", help="print each coordinator with its repos, status counts and last event")
    s.set_defaults(func=cmd_list)
    s = sub.add_parser("archive", help="move a finished coordinator to the home's archive/")
    s.add_argument("name")
    s.set_defaults(func=cmd_archive)
    s = sub.add_parser("lock", help="FIFO locks on shared devices, kept in the home's locks.json")
    ls = s.add_subparsers(dest="lock_cmd", required=True)
    s = ls.add_parser("acquire", help="take a lock, or with --wait queue until it is yours")
    s.add_argument("name")
    s.add_argument("--session", required=True)
    s.add_argument("--issue")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--max-hold", type=float, default=30, metavar="MINUTES", help="take over a holder older than this (default 30)")
    s.add_argument("--poll", type=float, default=10, metavar="SECONDS", help="seconds between checks while waiting (default 10)")
    s.set_defaults(func=cmd_lock_acquire)
    s = ls.add_parser("release", help="release a lock, or leave its queue")
    s.add_argument("name")
    s.add_argument("--session", required=True)
    s.add_argument("--note", default="", help="one-line result for the next holder")
    s.set_defaults(func=cmd_lock_release)
    s = ls.add_parser("status", help="print holders, notes and queues")
    s.add_argument("name", nargs="?")
    s.set_defaults(func=cmd_lock_status)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        args.func(args)
    except Fail as e:
        print(f"sdlc_state: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
