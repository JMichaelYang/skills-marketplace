import json
import re
import subprocess

SLUG = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
PR_RE = re.compile(rf"^(?:https?://github\.com/({SLUG})/pull/(\d+)(?:/.*)?|({SLUG})#(\d+))$")


class GitHubError(Exception):
    pass


def gh_json(*args):
    cmd = ["gh", *args]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise GitHubError("gh not found on PATH")
    if out.returncode:
        raise GitHubError(f"{' '.join(cmd)} failed: {out.stderr.strip()}")
    try:
        return json.loads(out.stdout)
    except ValueError:
        raise GitHubError(f"{' '.join(cmd)} did not return JSON")


def split(ref):
    slug, n = ref.rsplit("#", 1)
    return slug, int(n)


def pr_ref(text):
    m = PR_RE.match(str(text).strip())
    if not m:
        raise GitHubError(f"not a PR URL or owner/repo#n: {text}")
    if m.group(1):
        return f"{m.group(1)}#{int(m.group(2))}"
    return f"{m.group(3)}#{int(m.group(4))}"


def pr_url(ref):
    slug, n = split(ref)
    return f"https://github.com/{slug}/pull/{n}"


def linked(slug, n):
    data = gh_json("issue", "view", str(n), "-R", slug, "--json", "closedByPullRequestsReferences")
    refs = []
    for node in data.get("closedByPullRequestsReferences") or []:
        repo = node.get("repository") or {}
        owner = (repo.get("owner") or {}).get("login")
        name = repo.get("name")
        refs.append(f"{owner}/{name}#{node['number']}" if owner and name else f"{slug}#{node['number']}")
    return refs


def by_branch(slug, n, states):
    prs = gh_json("pr", "list", "-R", slug, "--state", "all", "--search", f"head:{n}-", "--json", "number,headRefName,state")
    refs = []
    for pr in prs:
        if (pr.get("headRefName") or "").startswith(f"{n}-"):
            r = f"{slug}#{pr['number']}"
            states[r] = pr.get("state")
            refs.append(r)
    return refs


def state_of(ref, states):
    if ref not in states:
        slug, n = split(ref)
        try:
            states[ref] = gh_json("pr", "view", str(n), "-R", slug, "--json", "state").get("state")
        except GitHubError:
            states[ref] = None
    return states[ref]


def find_prs(issue_ref, recorded=()):
    slug, n = split(issue_ref)
    states = {}
    found = [pr_ref(r) for r in recorded] + linked(slug, n)
    if not found:
        found = by_branch(slug, n, states)
    refs = []
    for r in found:
        if r not in refs:
            refs.append(r)
    return sorted(refs, key=lambda r: (state_of(r, states) != "OPEN", -split(r)[1]))
