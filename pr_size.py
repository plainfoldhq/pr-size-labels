#!/usr/bin/env python3
"""Plainfold PR Size: size labels for pull requests, plus a key-gated Pro tier.

Free:  label each PR XS..XXL by changed lines (ignoring lockfiles, build output and vendored code),
       and leave one comment (updated in place) when a PR reaches a size you choose.
Pro:   weekly stale-PR digest issue with 30-day review and merge stats; policy checks
       (size limit with a bypass label, linked issue, required PR-template sections).

Runs inside the composite action (action.yml). Standard library only, Python 3.10+ (tested in CI on 3.10).
Inputs arrive as PF_* environment variables. Nothing is stored outside the repository;
the only call that leaves GitHub is the Pro license check (key + seller id, nothing else).
"""
import datetime as dt
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request

POLAR_VALIDATE = "https://api.polar.sh/v1/customer-portal/license-keys/validate"
POLAR_ORG_ID = "c4784921-85ad-426d-935b-9ea2a01e54db"
# License-key benefit of the Pro subscription; set at publish. Keys of other Plainfold products do not unlock Pro.
PRO_BENEFIT_ID = "c51780ff-d800-4f13-995d-aaf932d26fbb"
PRO_URL = ("https://buy.polar.sh/polar_cl_sad3xrbM3QHGIOW0ElnEReCS6t1tJKhoqprjL2W4gW1"
           "?utm_source=github&utm_medium=action&utm_campaign=X17A&utm_content=log")
MARKER = "<!-- plainfold-pr-size -->"
DIGEST_MARKER = "<!-- plainfold-pr-digest -->"
DEFAULT_SIZES = "XS=10,S=30,M=100,L=500,XL=1000"
DEFAULT_IGNORE = [
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "poetry.lock", "Pipfile.lock", "uv.lock", "Cargo.lock", "go.sum", "composer.lock",
    "Gemfile.lock", "mix.lock", "pubspec.lock", "Podfile.lock", "packages.lock.json",
    "*.min.js", "*.min.css", "*.map",
    "dist/**", "build/**", "vendor/**", "node_modules/**", "third_party/**",
]
COLORS = {"XS": "3cbf00", "S": "5d9801", "M": "7f7203", "L": "a14c05", "XL": "c32607", "XXL": "e50009"}


class InputError(Exception):
    pass


# ---------- small helpers ----------

def one_line(text):
    """Make text safe for a workflow command: one line, no % or :: tricks."""
    return re.sub(r"\s+", " ", str(text)).replace("%", "%25").replace("::", ": :").strip()


def notice(msg):
    print(f"::notice::{one_line(msg)}")


def warning(msg):
    print(f"::warning::{one_line(msg)}")


def error(msg):
    print(f"::error::{one_line(msg)}")


def parse_time(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def truthy(s):
    return str(s).strip().lower() in ("1", "true", "yes", "on")


def split_list(s, commas=False):
    """One item per line (commas also split when commas=True); blank lines dropped."""
    text = str(s or "")
    if commas:
        text = text.replace(",", "\n")
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_sizes(s):
    """'XS=10,S=30,...' -> [('XS',10),...] ascending; anything >= the last bound is the next size up."""
    pairs = []
    for item in split_list(s or DEFAULT_SIZES, commas=True):
        if "=" not in item:
            raise InputError(f"sizes: '{item}' is not NAME=LINES")
        name, val = (x.strip() for x in item.split("=", 1))
        if not re.fullmatch(r"[A-Za-z0-9_+-]{1,20}", name):
            raise InputError(f"sizes: bad size name '{name}'")
        if not val.isdigit() or int(val) <= 0:
            raise InputError(f"sizes: '{val}' for {name} must be a positive whole number")
        pairs.append((name, int(val)))
    if not pairs:
        raise InputError("sizes: no NAME=LINES pairs given")
    bounds = [v for _, v in pairs]
    if bounds != sorted(bounds) or len(set(bounds)) != len(bounds):
        raise InputError("sizes: line counts must increase from left to right")
    return pairs


def size_names(pairs):
    names = [n for n, _ in pairs]
    last = names[-1]
    top = "XXL" if last == "XL" else last + "+"
    return names + [top]


def size_for(lines, pairs):
    for name, bound in pairs:
        if lines < bound:
            return name
    return size_names(pairs)[-1]


def glob_to_regex(pat):
    """gitignore-style: '**' spans directories, '*' and '?' stay inside one path part.
    A pattern without '/' matches the file name in any directory; 'dir/**' matches everything under dir."""
    anchored = "/" in pat.rstrip("/")
    pat = pat.lstrip("/")
    i, out = 0, []
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    body = "".join(out)
    if pat.endswith("/"):
        body += ".*"
    if not anchored:
        body = "(?:.*/)?" + body
    return re.compile(r"\A" + body + r"\Z")


def make_ignorer(patterns):
    regs = [glob_to_regex(p) for p in patterns]

    def ignored(path):
        return any(r.match(path) for r in regs)
    return ignored


def count_lines(files, ignored):
    """files: GitHub 'list pull request files' items. Renames count only their edits."""
    total, skipped = 0, 0
    for f in files:
        names = [f.get("filename", "")]
        if f.get("previous_filename"):
            names.append(f["previous_filename"])
        if all(ignored(n) for n in names):
            skipped += 1
            continue
        total += int(f.get("additions", 0)) + int(f.get("deletions", 0))
    return total, skipped


def has_linked_issue(body):
    body = strip_code(strip_comments(body or ""))
    return bool(re.search(r"(?<![\w&/])(?:[\w.-]+/[\w.-]+)?#\d+\b", body)
                or re.search(r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+", body))


def strip_comments(text):
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def strip_code(text):
    text = re.sub(r"^(```|~~~).*?^\1[^\n]*$", "", text, flags=re.S | re.M)
    return re.sub(r"`[^`\n]*`", "", text)


def norm_title(t):
    return re.sub(r"[\s?:.!]+$", "", t.strip().lstrip("#").strip().rstrip("#").strip()).lower()


def missing_sections(body, required):
    """Return the required headings that are absent or have no text under them."""
    body = strip_comments(body or "")
    heads = [(m.start(), m.end(), len(m.group(1)), norm_title(m.group(2)))
             for m in re.finditer(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", body, flags=re.M)]
    missing = []
    for want in required:
        w = norm_title(want)
        hit = None
        for idx, (s, e, level, title) in enumerate(heads):
            if title == w:
                hit = idx
                break
        if hit is None:
            missing.append(want)
            continue
        s, e, level, _ = heads[hit]
        end = len(body)
        for s2, _, level2, _ in heads[hit + 1:]:
            if level2 <= level:
                end = s2
                break
        content = body[e:end]
        content = re.sub(r"^\s*[-*]\s*\[ \]\s*$", "", content, flags=re.M)  # bare unchecked boxes
        content = re.sub(r"^#{1,6}[ \t].*$", "", content, flags=re.M)        # sub-headings only
        if not content.strip():
            missing.append(want)
    return missing


def median(xs):
    return statistics.median(xs) if xs else None


def fmt_hours(h):
    if h is None:
        return "n/a"
    if h < 48:
        return f"{h:.1f} h"
    return f"{h / 24:.1f} d"


# ---------- GitHub and Polar I/O ----------

class GitHub:
    def __init__(self, token, repo, api_url="https://api.github.com", dry_run=False):
        self.token, self.repo, self.base, self.dry_run = token, repo, api_url.rstrip("/"), dry_run
        self.writes = []

    def call(self, method, path, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        if method != "GET" and self.dry_run:
            self.writes.append((method, path, body))
            print(f"dry-run: {method} {path}")
            return {}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "plainfold-pr-size",
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}

    def pages(self, path, query=None, limit=3000):
        out, page = [], 1
        while len(out) < limit:
            q = dict(query or {}, per_page=100, page=page)
            batch = self.call("GET", path, query=q)
            if not batch:
                break
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out[:limit]


def validate_key(key, opener=urllib.request.urlopen, now=None):
    """True only for a granted, unexpired key of this seller. Any error -> False (never fails a build)."""
    if not key:
        return False
    body = json.dumps({"key": key.strip(), "organization_id": POLAR_ORG_ID, "benefit_id": PRO_BENEFIT_ID}).encode()
    req = urllib.request.Request(POLAR_VALIDATE, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "plainfold-pr-size"})
    try:
        with opener(req, timeout=5) as r:
            data = json.loads(r.read() or b"{}")
        if not isinstance(data, dict) or data.get("status") != "granted":
            return False
        if data.get("benefit_id") != PRO_BENEFIT_ID:
            return False
        exp = data.get("expires_at")
        if exp:
            exp = parse_time(re.sub(r"\.\d+", "", exp))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=dt.timezone.utc)
            return exp > (now or dt.datetime.now(dt.timezone.utc))
        return True
    except Exception:  # 404 = unknown, revoked or expired key; bad data and network trouble land here too
        return False


# ---------- features ----------

def label_pr(gh, pr, cfg):
    num = pr["number"]
    files = gh.pages(f"/repos/{gh.repo}/pulls/{num}/files", limit=3000)
    lines, skipped = count_lines(files, cfg["ignored"])
    if len(files) >= 3000:
        warning("GitHub lists at most 3000 files per pull request; the size counts those 3000 only.")
    size = size_for(lines, cfg["sizes"])
    names = size_names(cfg["sizes"])
    want = cfg["prefix"] + size
    current = {l["name"] for l in pr.get("labels", [])}
    print(f"PR #{num}: {lines} changed lines counted ({skipped} ignored file(s)) -> {size}")
    write_ok = True
    try:
        for name in names:
            label = cfg["prefix"] + name
            if label in current and label != want:
                try:
                    gh.call("DELETE", f"/repos/{gh.repo}/issues/{num}/labels/{urllib.parse.quote(label, safe='')}")
                except urllib.error.HTTPError as e:
                    if e.code != 404:  # already removed by another run
                        raise
        if want not in current:
            ensure_label(gh, want, COLORS.get(size, "bfd4f2"), f"Pull request size: {size}")
            gh.call("POST", f"/repos/{gh.repo}/issues/{num}/labels", {"labels": [want]})
        comment_at = cfg["comment_at"]
        if comment_at and comment_at in names:
            if names.index(size) >= names.index(comment_at):
                upsert_comment(gh, num, size_comment(lines, size, skipped, cfg))
            else:
                upsert_comment(gh, num, None, shrunk=f"This pull request is now size {size} "
                               f"({lines} changed lines). {MARKER}")
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            write_ok = False
            notice(f"Size {size} ({lines} lines), but the token cannot write labels or comments here "
                   f"(HTTP {e.code}; pull requests from forks get a read-only token). See the README.")
        else:
            raise
    return {"lines": lines, "size": size, "write_ok": write_ok}


def ensure_label(gh, name, color, desc):
    try:
        gh.call("GET", f"/repos/{gh.repo}/labels/{urllib.parse.quote(name, safe='')}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        try:
            gh.call("POST", f"/repos/{gh.repo}/labels", {"name": name, "color": color, "description": desc})
        except urllib.error.HTTPError as e2:
            if e2.code != 422:  # 422 = created meanwhile by another run
                raise


def size_comment(lines, size, skipped, cfg):
    names = size_names(cfg["sizes"])
    rows = []
    lo = 0
    for (name, bound) in cfg["sizes"]:
        rows.append(f"| {name} | {lo}-{bound - 1} |")
        lo = bound
    rows.append(f"| {names[-1]} | {lo}+ |")
    extra = f" {skipped} ignored file(s) (lockfiles, build output, vendored code) are not counted." if skipped else ""
    return (f"{MARKER}\n**This pull request is size {size}: {lines} changed lines.**{extra}\n\n"
            "Smaller pull requests are reviewed faster and more carefully. If you can, split this one "
            "into parts that can be reviewed and merged on their own.\n\n"
            "| Size | Changed lines |\n|---|---|\n" + "\n".join(rows) + "\n\n"
            "<sub>Plainfold PR Size. This comment is updated in place.</sub>")


def upsert_comment(gh, num, body, shrunk=None):
    comments = gh.pages(f"/repos/{gh.repo}/issues/{num}/comments", limit=1000)
    mine = [c for c in comments if MARKER in (c.get("body") or "")
            and (c.get("user") or {}).get("type") == "Bot"]
    if body is None:
        if mine and mine[0].get("body") != shrunk:
            gh.call("PATCH", f"/repos/{gh.repo}/issues/comments/{mine[0]['id']}", {"body": shrunk})
        return
    if mine:
        if mine[0].get("body") != body:
            gh.call("PATCH", f"/repos/{gh.repo}/issues/comments/{mine[0]['id']}", {"body": body})
    else:
        gh.call("POST", f"/repos/{gh.repo}/issues/{num}/comments", {"body": body})


def policy_problems(pr, result, cfg):
    problems = []
    labels = {l["name"] for l in pr.get("labels", [])}
    if cfg["max_lines"] and result["lines"] > cfg["max_lines"]:
        if cfg["bypass_label"] and cfg["bypass_label"] in labels:
            print(f"size limit: {result['lines']} > {cfg['max_lines']} lines, bypassed by label '{cfg['bypass_label']}'")
        else:
            how = f" or add the label '{cfg['bypass_label']}'" if cfg["bypass_label"] else ""
            problems.append(f"{result['lines']} changed lines is over the limit of {cfg['max_lines']}. "
                            f"Split the pull request{how}.")
    if cfg["require_issue"] and not has_linked_issue(pr.get("body")):
        problems.append("The description does not reference an issue (for example 'Fixes #123').")
    if cfg["sections"]:
        miss = missing_sections(pr.get("body"), cfg["sections"])
        if miss:
            problems.append("Fill in these sections of the description: " + ", ".join(miss) + ".")
    return problems


def pr_lines(gh, num, cache):
    if num not in cache:
        p = gh.call("GET", f"/repos/{gh.repo}/pulls/{num}")
        cache[num] = int(p.get("additions", 0)) + int(p.get("deletions", 0))
    return cache[num]


def first_review_at(gh, pr):
    author = (pr.get("user") or {}).get("login")
    reviews = gh.pages(f"/repos/{gh.repo}/pulls/{pr['number']}/reviews", limit=300)
    times = [parse_time(r.get("submitted_at")) for r in reviews
             if (r.get("user") or {}).get("login") != author and r.get("submitted_at")
             and r.get("state") != "PENDING"]
    return min(times) if times else None


def build_digest(gh, now, cfg):
    since = now - dt.timedelta(days=30)
    open_prs = gh.pages(f"/repos/{gh.repo}/pulls", {"state": "open", "sort": "created", "direction": "asc"},
                        limit=cfg["digest_limit"])
    cache = {}
    rows = []
    for pr in open_prs:
        created = parse_time(pr["created_at"])
        updated = parse_time(pr["updated_at"])
        first = first_review_at(gh, pr)
        lines = pr_lines(gh, pr["number"], cache)
        rows.append({
            "n": pr["number"], "title": pr.get("title", ""), "author": (pr.get("user") or {}).get("login", "?"),
            "draft": bool(pr.get("draft")), "age_h": (now - created).total_seconds() / 3600,
            "idle_h": (now - updated).total_seconds() / 3600, "lines": lines,
            "size": size_for(lines, cfg["sizes"]), "reviewed": first is not None,
            "reviewers": len(pr.get("requested_reviewers") or []) + len(pr.get("requested_teams") or []),
        })
    closed = []
    for pr in gh.pages(f"/repos/{gh.repo}/pulls", {"state": "closed", "sort": "updated", "direction": "desc"},
                       limit=cfg["digest_limit"]):
        if parse_time(pr["updated_at"]) < since:
            break
        merged = parse_time(pr.get("merged_at"))
        if merged and merged >= since:
            closed.append(pr)
    merged_stats = []
    for pr in closed:
        created = parse_time(pr["created_at"])
        first = first_review_at(gh, pr)
        merged_stats.append({
            "author": (pr.get("user") or {}).get("login", "?"),
            "lines": pr_lines(gh, pr["number"], cache),
            "review_h": (first - created).total_seconds() / 3600 if first else None,
            "merge_h": (parse_time(pr["merged_at"]) - created).total_seconds() / 3600,
        })
    return rows, merged_stats


HISTORY_RE = re.compile(r"<!-- plainfold-pr-history (\[.*?\]) -->", re.S)


def week_entry(rows, merged, now, cfg):
    stale_h = cfg["stale_days"] * 24
    rv = [m["review_h"] for m in merged if m["review_h"] is not None]
    rnd = lambda x: None if x is None else round(x, 1)  # noqa: E731
    return {"date": now.strftime("%Y-%m-%d"), "open": len(rows),
            "waiting": sum(1 for r in rows if not r["draft"] and not r["reviewed"]),
            "stale": sum(1 for r in rows if r["idle_h"] >= stale_h), "merged": len(merged),
            "size": rnd(median([m["lines"] for m in merged])), "review_h": rnd(median(rv)),
            "merge_h": rnd(median([m["merge_h"] for m in merged]))}


def read_history(body):
    m = HISTORY_RE.search(body or "")
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
        return [d for d in data if isinstance(d, dict) and isinstance(d.get("date"), str)]
    except ValueError:
        return []


def add_history(history, entry, keep=12):
    history = [h for h in history if h["date"] != entry["date"]] + [entry]
    return history[-keep:]


def history_lines(history):
    if len(history) < 2:
        return ["_Trend: starts with the next run (one row per run day, last 12 kept)._", ""]
    out = ["### Trend (one row per run day)", "",
           "| Run | Open | Waiting for review | Stale | Merged (30 d) | Median size | Median time to first review | Median time to merge |",
           "|---|---|---|---|---|---|---|---|"]
    for h in reversed(history):
        size = "n/a" if h.get("size") is None else f"{h['size']:.0f}"
        out.append(f"| {h['date']} | {h.get('open', '')} | {h.get('waiting', '')} | {h.get('stale', '')} | "
                   f"{h.get('merged', '')} | {size} | {fmt_hours(h.get('review_h'))} | {fmt_hours(h.get('merge_h'))} |")
    return out + [""]


def digest_body(rows, merged, now, cfg, history=None):
    stale_h = cfg["stale_days"] * 24
    out = [DIGEST_MARKER, f"_Updated {now.strftime('%Y-%m-%d %H:%M')} UTC by Plainfold PR Size Pro._", ""]
    waiting = [r for r in rows if not r["draft"] and not r["reviewed"]]
    stale = [r for r in rows if r["idle_h"] >= stale_h]
    out.append(f"**Open pull requests: {len(rows)}** ({sum(r['draft'] for r in rows)} draft). "
               f"Waiting for a first review: {len(waiting)}. No activity for {cfg['stale_days']}+ days: {len(stale)}.")
    out.append("")
    if rows:
        out.append("| PR | Author | Size | Age | Last activity | Review |")
        out.append("|---|---|---|---|---|---|")
        for r in sorted(rows, key=lambda r: -r["idle_h"]):
            rev = "draft" if r["draft"] else ("reviewed" if r["reviewed"] else
                                              f"waiting ({r['reviewers']} requested)" if r["reviewers"] else "waiting, none requested")
            flag = " (stale)" if r["idle_h"] >= stale_h else ""
            out.append(f"| #{r['n']} | `{r['author']}` | {r['size']} ({r['lines']}) | {fmt_hours(r['age_h'])} | "
                       f"{fmt_hours(r['idle_h'])} ago{flag} | {rev} |")
        out.append("")
    out.append(f"### Last 30 days: {len(merged)} merged")
    if merged:
        rv = [m["review_h"] for m in merged if m["review_h"] is not None]
        out.append(f"- Median size: {median([m['lines'] for m in merged]):.0f} changed lines")
        out.append(f"- Median time to first review: {fmt_hours(median(rv))} ({len(merged) - len(rv)} merged without a review)")
        out.append(f"- Median time to merge: {fmt_hours(median([m['merge_h'] for m in merged]))}")
        out.append("")
        out.append("| Author | Merged | Median size | Median time to first review | Median time to merge |")
        out.append("|---|---|---|---|---|")
        by = {}
        for m in merged:
            by.setdefault(m["author"], []).append(m)
        for a, ms in sorted(by.items(), key=lambda kv: -len(kv[1])):
            rv = [m["review_h"] for m in ms if m["review_h"] is not None]
            out.append(f"| `{a}` | {len(ms)} | {median([m['lines'] for m in ms]):.0f} | {fmt_hours(median(rv))} | "
                       f"{fmt_hours(median([m['merge_h'] for m in ms]))} |")
    out.append("")
    if history is not None:
        out.extend(history_lines(history))
        out.append(f"<!-- plainfold-pr-history {json.dumps(history, separators=(',', ':'))} -->")
    out.append("<sub>Sizes here are additions + deletions as GitHub reports them (no ignore patterns). "
               "This issue is updated in place on each scheduled run.</sub>")
    return "\n".join(out)


def slack_text(entry, url, title):
    return (f"{title}: {entry['open']} open pull requests, {entry['waiting']} waiting for a first review, "
            f"{entry['stale']} stale. Last 30 days: {entry['merged']} merged, median time to first review "
            f"{fmt_hours(entry['review_h'])}, median time to merge {fmt_hours(entry['merge_h'])}. {url}").strip()


def post_slack(webhook, text, opener=urllib.request.urlopen):
    """Post to the team's own Slack incoming webhook. Failure is a warning, never a failed build."""
    if not re.fullmatch(r"https://hooks\.slack\.com/[A-Za-z0-9/_-]+", webhook or ""):
        warning("slack-webhook must be a https://hooks.slack.com/... incoming webhook URL; not sent.")
        return False
    req = urllib.request.Request(webhook, data=json.dumps({"text": text}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "plainfold-pr-size"})
    try:
        with opener(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:
        warning(f"Slack post failed ({type(e).__name__}); the digest issue was still updated.")
        return False


def find_digest(gh, title):
    issues = gh.pages(f"/repos/{gh.repo}/issues", {"state": "all", "sort": "updated", "direction": "desc"},
                      limit=1000)
    mine = [i for i in issues if "pull_request" not in i and i.get("title") == title
            and DIGEST_MARKER in (i.get("body") or "") and (i.get("user") or {}).get("type") == "Bot"]
    return mine[0] if mine else None


def upsert_digest(gh, title, body, existing=None):
    mine = [existing] if existing else []
    if mine:
        patch = {"body": body}
        if mine[0].get("state") == "closed":
            patch["state"] = "open"
        gh.call("PATCH", f"/repos/{gh.repo}/issues/{mine[0]['number']}", patch)
        return mine[0].get("html_url", "")
    made = gh.call("POST", f"/repos/{gh.repo}/issues", {"title": title, "body": body})
    return made.get("html_url", "")


# ---------- entry point ----------

def read_config(env):
    sizes = parse_sizes(env.get("PF_SIZES", ""))
    names = size_names(sizes)
    comment_at = env.get("PF_COMMENT_AT", "L").strip()
    if comment_at.lower() in ("", "none", "off", "false"):
        comment_at = ""
    elif comment_at not in names:
        raise InputError(f"comment-at: '{comment_at}' is not one of {', '.join(names)} (or 'none')")
    ignore = ([] if not truthy(env.get("PF_DEFAULT_IGNORES", "true")) else list(DEFAULT_IGNORE))
    ignore += split_list(env.get("PF_IGNORE", ""))
    max_lines = env.get("PF_MAX_LINES", "").strip()
    if max_lines and (not max_lines.isdigit() or int(max_lines) <= 0):
        raise InputError("max-lines must be a positive whole number")
    stale = env.get("PF_STALE_DAYS", "3").strip() or "3"
    if not stale.isdigit() or int(stale) <= 0:
        raise InputError("stale-days must be a positive whole number")
    mode = env.get("PF_MODE", "auto").strip() or "auto"
    if mode not in ("auto", "label", "digest"):
        raise InputError("mode must be auto, label or digest")
    return {
        "sizes": sizes, "prefix": env.get("PF_PREFIX", "size/"), "comment_at": comment_at,
        "ignored": make_ignorer(ignore), "max_lines": int(max_lines) if max_lines else 0,
        "bypass_label": env.get("PF_BYPASS_LABEL", "").strip(),
        "require_issue": truthy(env.get("PF_REQUIRE_ISSUE", "false")),
        "sections": split_list(env.get("PF_SECTIONS", "")), "stale_days": int(stale),
        "digest_title": env.get("PF_DIGEST_TITLE", "").strip() or "Pull request digest",
        "digest_limit": 300, "slack": env.get("PF_SLACK_WEBHOOK", "").strip(), "mode": mode, "dry_run": truthy(env.get("PF_DRY_RUN", "false")),
    }


def write_outputs(path, values):
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={one_line(v)}\n")


def run(env, gh=None, key_ok=None, now=None):
    cfg = read_config(env)
    now = now or dt.datetime.now(dt.timezone.utc)
    event_name = env.get("GITHUB_EVENT_NAME", "")
    event = {}
    if env.get("GITHUB_EVENT_PATH") and os.path.exists(env["GITHUB_EVENT_PATH"]):
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            event = json.load(f)
    gh = gh or GitHub(env.get("PF_TOKEN", ""), env.get("GITHUB_REPOSITORY", ""),
                      env.get("GITHUB_API_URL", "https://api.github.com"), cfg["dry_run"])
    pro_wanted = bool(env.get("PF_PRO_KEY", "").strip())
    pro = key_ok if key_ok is not None else validate_key(env.get("PF_PRO_KEY", ""))
    if pro_wanted and not pro:
        notice("Pro key not accepted (unknown, expired or no network); running the free features only.")
    out = {"size": "", "lines": "", "pro": str(pro).lower(), "digest-url": ""}

    mode = cfg["mode"]
    if mode == "auto":
        mode = "label" if "pull_request" in event else (
            "digest" if event_name in ("schedule", "workflow_dispatch") else "")
    if mode == "label":
        pr = event.get("pull_request")
        if not pr:
            notice("mode 'label' needs a pull_request or pull_request_target event; nothing to do.")
            write_outputs(env.get("GITHUB_OUTPUT"), out)
            return 0
        if pr.get("state") == "closed":
            print("pull request is closed; nothing to do")
            write_outputs(env.get("GITHUB_OUTPUT"), out)
            return 0
        res = label_pr(gh, pr, cfg)
        out.update(size=res["size"], lines=str(res["lines"]))
        wants_policy = cfg["max_lines"] or cfg["require_issue"] or cfg["sections"]
        problems = []
        if wants_policy and pro:
            problems = policy_problems(pr, res, cfg)
        elif wants_policy:
            notice("Policy checks (max-lines, require-linked-issue, required-sections) need a Pro key; skipped. "
                   f"Pro: {PRO_URL}")
        if not pro and not wants_policy:
            print(f"Plainfold PR Size Pro adds a weekly stale-PR digest, review-time stats and policy checks: {PRO_URL}")
        write_outputs(env.get("GITHUB_OUTPUT"), out)
        for p in problems:
            error(p)
        return 1 if problems else 0
    if mode == "digest":
        if not pro:
            notice(f"The pull request digest is a Pro feature; skipped. Pro: {PRO_URL}")
            write_outputs(env.get("GITHUB_OUTPUT"), out)
            return 0
        rows, merged = build_digest(gh, now, cfg)
        existing = find_digest(gh, cfg["digest_title"])
        entry = week_entry(rows, merged, now, cfg)
        history = add_history(read_history(existing.get("body") if existing else ""), entry)
        url = upsert_digest(gh, cfg["digest_title"], digest_body(rows, merged, now, cfg, history), existing)
        if cfg["slack"] and cfg["dry_run"]:
            print("dry-run: would post the summary to Slack")
        elif cfg["slack"]:
            post_slack(cfg["slack"], slack_text(entry, url, cfg["digest_title"]))
        print(f"digest: {len(rows)} open, {len(merged)} merged in 30 days {url}")
        out["digest-url"] = url
        write_outputs(env.get("GITHUB_OUTPUT"), out)
        return 0
    notice(f"No pull request in this '{event_name}' event and mode is auto; nothing to do.")
    write_outputs(env.get("GITHUB_OUTPUT"), out)
    return 0


def main():
    try:
        return run(dict(os.environ))
    except InputError as e:
        error(f"Input error: {e}")
        return 2
    except urllib.error.HTTPError as e:
        error(f"GitHub API error HTTP {e.code} on {e.url.split('?')[0] if e.url else ''}; "
              "check the job's permissions (README).")
        return 1
    except Exception as e:  # network trouble or an unexpected API reply: one clean line, no traceback
        error(f"Plainfold PR Size stopped: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
