import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pr_size as P  # noqa: E402

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    """Serves GET routes from a dict and records writes; mimics GitHub's 404 for missing labels."""

    def __init__(self, routes, deny_writes=False):
        self.repo = "o/r"
        self.routes = routes
        self.writes = []
        self.deny = deny_writes

    def call(self, method, path, body=None, query=None):
        if method == "GET":
            key = path if not query else f"{path}?page={query.get('page', 1)}"
            if key in self.routes:
                return self.routes[key]
            if path in self.routes and not query:
                return self.routes[path]
            if path in self.routes and query and query.get("page", 1) == 1:
                return self.routes[path]
            if query and query.get("page", 1) > 1:
                return []
            raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
        if self.deny:
            raise urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(b""))
        self.writes.append((method, path, body))
        if method == "POST" and path.endswith("/issues"):
            return {"html_url": "https://github.com/o/r/issues/99", "number": 99}
        return {}

    pages = P.GitHub.pages


def files(*specs):
    return [{"filename": n, "additions": a, "deletions": d} for n, a, d in specs]


def env(**kw):
    base = {"PF_SIZES": "", "PF_PREFIX": "size/", "PF_COMMENT_AT": "L", "PF_DEFAULT_IGNORES": "true",
            "PF_MODE": "auto", "GITHUB_REPOSITORY": "o/r"}
    base.update({k: str(v) for k, v in kw.items()})
    return base


def event_file(payload):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(payload, f)
    f.close()
    return f.name


class Helpers(unittest.TestCase):
    def test_sizes_default(self):
        s = P.parse_sizes("")
        self.assertEqual(P.size_names(s), ["XS", "S", "M", "L", "XL", "XXL"])
        cases = {0: "XS", 9: "XS", 10: "S", 29: "S", 30: "M", 99: "M", 100: "L", 499: "L",
                 500: "XL", 999: "XL", 1000: "XXL", 10 ** 6: "XXL"}
        for n, want in cases.items():
            self.assertEqual(P.size_for(n, s), want, n)

    def test_sizes_custom_and_errors(self):
        s = P.parse_sizes("small=50\nbig=400")
        self.assertEqual(P.size_names(s), ["small", "big", "big+"])
        self.assertEqual(P.size_for(400, s), "big+")
        for bad in ("XS=10,S=5", "XS=0", "XS", "X S=3", "XS=10,S=10", "XS=-1", "XS=1.5"):
            with self.assertRaises(P.InputError, msg=bad):
                P.parse_sizes(bad)

    def test_globs(self):
        ig = P.make_ignorer(P.DEFAULT_IGNORE + ["docs/generated/**", "/root-only.txt", "*.pb.go"])
        yes = ["package-lock.json", "web/package-lock.json", "a/b/yarn.lock", "go.sum", "dist/app.js",
               "dist/a/b.js", "vendor/x/y.go", "static/app.min.js", "x.js.map", "docs/generated/a/b.md",
               "root-only.txt", "api/v1/x.pb.go", "node_modules/a/index.js"]
        no = ["src/dist.py", "src/app.js", "distro/a.js", "lib/vendorx.go", "docs/guide.md",
              "sub/root-only.txt", "package.json", "README.md", "app.min.jsx"]
        for p in yes:
            self.assertTrue(ig(p), p)
        for p in no:
            self.assertFalse(ig(p), p)

    def test_nested_dir_patterns(self):
        ig = P.make_ignorer(["**/fixtures/**", "gen/"])
        self.assertTrue(ig("fixtures/a.json"))
        self.assertTrue(ig("a/b/fixtures/c/d.json"))
        self.assertTrue(ig("gen/x.go"))
        self.assertFalse(ig("src/gen.go"))

    def test_no_default_ignores(self):
        cfg = P.read_config(env(PF_DEFAULT_IGNORES="false"))
        self.assertFalse(cfg["ignored"]("package-lock.json"))

    def test_count_lines_renames(self):
        ig = P.make_ignorer(P.DEFAULT_IGNORE)
        fs = files(("src/a.py", 10, 5), ("package-lock.json", 900, 900)) + [
            {"filename": "src/new.py", "previous_filename": "src/old.py", "additions": 2, "deletions": 1},
            {"filename": "dist/b.js", "previous_filename": "src/b.js", "additions": 4, "deletions": 0}]
        self.assertEqual(P.count_lines(fs, ig), (22, 1))

    def test_linked_issue(self):
        for body in ("Fixes #12", "see #3.", "closes o/r#44", "https://github.com/o/r/issues/7", "#1"):
            self.assertTrue(P.has_linked_issue(body), body)
        for body in ("", None, "abc#12", "&#123;", "no issue", "https://github.com/o/r/pull/7",
                     "<!-- Closes #123 -->", "```\nfix #4\n```", "run `x #5`"):
            self.assertFalse(P.has_linked_issue(body), body)

    def test_sections(self):
        body = ("## Summary\nAdds x.\n\n## Testing\n<!-- describe -->\n- [ ] \n\n## Risk\n### Details\n\n"
                "## Rollout\nnone\n")
        self.assertEqual(P.missing_sections(body, ["Summary", "Testing", "Risk", "Rollout", "Screenshots"]),
                         ["Testing", "Risk", "Screenshots"])
        self.assertEqual(P.missing_sections("# summary ##\ntext", ["## Summary"]), [])
        self.assertEqual(P.missing_sections("## Testing\n- [x] unit tests\n", ["Testing"]), [])
        self.assertEqual(P.missing_sections(None, ["A"]), ["A"])
        self.assertEqual(P.missing_sections("## How was this tested?\nunit", ["How was this tested"]), [])
        self.assertEqual(P.read_config(env(PF_SECTIONS="## Summary\nTesting, rollout"))["sections"],
                         ["## Summary", "Testing, rollout"])
        with self.assertRaises(P.InputError):
            P.parse_sizes(",")

    def test_one_line(self):
        self.assertEqual(P.one_line("a\n::error::x %0A"), "a : :error: :x %250A")

    def test_config_errors(self):
        for kw in ({"PF_COMMENT_AT": "Q"}, {"PF_MAX_LINES": "x"}, {"PF_MAX_LINES": "0"},
                   {"PF_STALE_DAYS": "-2"}, {"PF_MODE": "both"}):
            with self.assertRaises(P.InputError, msg=kw):
                P.read_config(env(**kw))
        self.assertEqual(P.read_config(env(PF_COMMENT_AT="none"))["comment_at"], "")


class FakeResp:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self.data).encode()


class License(unittest.TestCase):
    def test_granted(self):
        seen = {}

        def opener(req, timeout):
            seen["body"] = json.loads(req.data)
            seen["timeout"] = timeout
            return FakeResp({"status": "granted", "expires_at": None, "benefit_id": P.PRO_BENEFIT_ID})
        self.assertTrue(P.validate_key(" k1 ", opener=opener, now=NOW))
        self.assertEqual(seen["body"], {"key": "k1", "organization_id": P.POLAR_ORG_ID,
                                        "benefit_id": P.PRO_BENEFIT_ID})
        self.assertEqual(seen["timeout"], 5)

    def test_rejections(self):
        def make(data=None, exc=None):
            def opener(req, timeout):
                if exc:
                    raise exc
                return FakeResp(data)
            return opener
        b = P.PRO_BENEFIT_ID
        self.assertFalse(P.validate_key("", opener=make({"status": "granted", "benefit_id": b})))
        self.assertFalse(P.validate_key("k", opener=make({"status": "revoked", "benefit_id": b})))
        self.assertFalse(P.validate_key("k", opener=make({"status": "granted", "benefit_id": "other-product"})))
        self.assertFalse(P.validate_key("k", opener=make({"status": "granted", "benefit_id": b, "expires_at": iso(NOW - dt.timedelta(days=1))}), now=NOW))
        self.assertTrue(P.validate_key("k", opener=make({"status": "granted", "benefit_id": b, "expires_at": iso(NOW + dt.timedelta(days=1))}), now=NOW))
        for odd in ("2027-01-01T00:00:00", "2027-01-01T00:00:00.1234Z", "2027-01-01T00:00:00.12+00:00"):
            self.assertTrue(P.validate_key("k", opener=make({"status": "granted", "benefit_id": b, "expires_at": odd}), now=NOW), odd)
        self.assertFalse(P.validate_key("k", opener=make({"status": "granted", "benefit_id": b, "expires_at": "garbage"}), now=NOW))
        self.assertFalse(P.validate_key("k", opener=make(["granted"])))
        self.assertFalse(P.validate_key("k", opener=make(exc=urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b"")))))
        self.assertFalse(P.validate_key("k", opener=make(exc=TimeoutError())))
        self.assertFalse(P.validate_key("k", opener=make(exc=ValueError("bad json"))))


def pr_event(number=5, labels=(), body="", state="open"):
    return {"pull_request": {"number": number, "labels": [{"name": n} for n in labels], "body": body,
                             "state": state}}


class Label(unittest.TestCase):
    def run_label(self, fs, labels=(), body="", key_ok=False, comments=(), deny=False, **kw):
        routes = {"/repos/o/r/pulls/5/files": fs, "/repos/o/r/issues/5/comments": list(comments)}
        gh = FakeGitHub(routes, deny_writes=deny)
        out = tempfile.NamedTemporaryFile("w", delete=False)
        out.close()
        e = env(GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH=event_file(pr_event(labels=labels, body=body)),
                GITHUB_OUTPUT=out.name, **kw)
        rc = P.run(e, gh=gh, key_ok=key_ok, now=NOW)
        with open(out.name) as fh:
            outputs = dict(line.split("=", 1) for line in fh.read().splitlines())
        return rc, gh, outputs

    def test_small_pr_labels_no_comment(self):
        rc, gh, out = self.run_label(files(("a.py", 3, 2), ("yarn.lock", 4000, 10)))
        self.assertEqual(rc, 0)
        self.assertEqual(out["size"], "XS")
        self.assertEqual(out["lines"], "5")
        self.assertEqual(out["pro"], "false")
        self.assertIn(("POST", "/repos/o/r/labels", {"name": "size/XS", "color": "3cbf00",
                                                     "description": "Pull request size: XS"}), gh.writes)
        self.assertIn(("POST", "/repos/o/r/issues/5/labels", {"labels": ["size/XS"]}), gh.writes)
        self.assertFalse([w for w in gh.writes if "comments" in w[1]])

    def test_relabel_removes_old(self):
        rc, gh, out = self.run_label(files(("a.py", 60, 0)), labels=["size/XS", "bug"])
        self.assertEqual(out["size"], "M")
        self.assertIn(("DELETE", "/repos/o/r/issues/5/labels/size%2FXS", None), gh.writes)
        self.assertFalse([w for w in gh.writes if w[0] == "DELETE" and "bug" in w[1]])

    def test_unchanged_label_no_writes(self):
        rc, gh, out = self.run_label(files(("a.py", 60, 0)), labels=["size/M"])
        self.assertEqual(gh.writes, [])

    def test_large_pr_comment_then_update(self):
        rc, gh, out = self.run_label(files(("a.py", 400, 200)), labels=["size/XL"])
        posts = [w for w in gh.writes if w[1] == "/repos/o/r/issues/5/comments"]
        self.assertEqual(len(posts), 1)
        self.assertIn("size XL: 600 changed lines", posts[0][2]["body"])
        # second run with that comment present and same size: no write
        old = {"id": 77, "body": posts[0][2]["body"], "user": {"type": "Bot"}}
        rc, gh, out = self.run_label(files(("a.py", 400, 200)), labels=["size/XL"], comments=[old])
        self.assertEqual(gh.writes, [])
        # PR shrinks: the comment is patched, not duplicated
        rc, gh, out = self.run_label(files(("a.py", 20, 0)), labels=["size/XL"], comments=[old])
        patch = [w for w in gh.writes if w[0] == "PATCH"]
        self.assertEqual(patch[0][1], "/repos/o/r/issues/comments/77")
        self.assertIn("now size S", patch[0][2]["body"])
        # a human comment that quotes the marker is not edited
        fake = {"id": 78, "body": posts[0][2]["body"], "user": {"type": "User"}}
        rc, gh, out = self.run_label(files(("a.py", 400, 200)), labels=["size/XL"], comments=[fake])
        self.assertEqual([w[0] for w in gh.writes], ["POST"])

    def test_fork_read_only_token(self):
        rc, gh, out = self.run_label(files(("a.py", 3, 0)), deny=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out["size"], "XS")

    def test_policy_needs_pro(self):
        rc, gh, out = self.run_label(files(("a.py", 3000, 0)), PF_MAX_LINES="400", key_ok=False)
        self.assertEqual(rc, 0)

    def test_policy_with_pro(self):
        rc, gh, out = self.run_label(files(("a.py", 3000, 0)), PF_MAX_LINES="400", key_ok=True)
        self.assertEqual(rc, 1)
        self.assertEqual(out["pro"], "true")
        rc, gh, out = self.run_label(files(("a.py", 3000, 0)), labels=["big-ok"], PF_MAX_LINES="400",
                                     PF_BYPASS_LABEL="big-ok", key_ok=True)
        self.assertEqual(rc, 0)
        rc, gh, out = self.run_label(files(("a.py", 3, 0)), PF_REQUIRE_ISSUE="true", key_ok=True, body="no ref")
        self.assertEqual(rc, 1)
        rc, gh, out = self.run_label(files(("a.py", 3, 0)), PF_REQUIRE_ISSUE="true", key_ok=True, body="Fixes #9")
        self.assertEqual(rc, 0)
        rc, gh, out = self.run_label(files(("a.py", 3, 0)), PF_SECTIONS="Summary\nTesting", key_ok=True,
                                     body="## Summary\nx\n## Testing\n")
        self.assertEqual(rc, 1)

    def test_closed_pr_and_no_pr(self):
        gh = FakeGitHub({})
        e = env(GITHUB_EVENT_NAME="pull_request",
                GITHUB_EVENT_PATH=event_file(pr_event(state="closed")))
        self.assertEqual(P.run(e, gh=gh, key_ok=False, now=NOW), 0)
        e = env(GITHUB_EVENT_NAME="push", GITHUB_EVENT_PATH=event_file({"ref": "refs/heads/main"}))
        self.assertEqual(P.run(e, gh=gh, key_ok=False, now=NOW), 0)
        self.assertEqual(gh.writes, [])


class Digest(unittest.TestCase):
    def routes(self):
        def pr(n, created_days, updated_days, author="ann", draft=False, merged_days=None, reviewers=0):
            d = {"number": n, "title": f"PR {n}", "user": {"login": author}, "draft": draft,
                 "created_at": iso(NOW - dt.timedelta(days=created_days)),
                 "updated_at": iso(NOW - dt.timedelta(days=updated_days)),
                 "requested_reviewers": [{"login": "x"}] * reviewers, "requested_teams": []}
            if merged_days is not None:
                d["merged_at"] = iso(NOW - dt.timedelta(days=merged_days))
            return d
        open_prs = [pr(1, 10, 6, reviewers=1), pr(2, 2, 0.5, author="bob"), pr(3, 1, 1, draft=True)]
        closed = [pr(10, 5, 4, merged_days=4), pr(11, 9, 6, author="bob", merged_days=6),
                  pr(12, 8, 7), pr(13, 50, 40, merged_days=40)]
        r = {"/repos/o/r/pulls": open_prs}
        r["/repos/o/r/pulls?state"] = None
        reviews = {1: [], 2: [{"user": {"login": "cy"}, "state": "APPROVED",
                               "submitted_at": iso(NOW - dt.timedelta(days=1))}], 3: [],
                   10: [{"user": {"login": "ann"}, "state": "COMMENTED", "submitted_at": iso(NOW - dt.timedelta(days=5))},
                        {"user": {"login": "bob"}, "state": "APPROVED", "submitted_at": iso(NOW - dt.timedelta(days=4, hours=12))}],
                   11: []}
        for n, rv in reviews.items():
            r[f"/repos/o/r/pulls/{n}/reviews"] = rv
        sizes = {1: 40, 2: 600, 3: 5, 10: 20, 11: 200}
        for n, s in sizes.items():
            r[f"/repos/o/r/pulls/{n}"] = {"additions": s, "deletions": 0}
        return r, open_prs, closed

    def gh(self, issues=()):
        r, open_prs, closed = self.routes()

        class G(FakeGitHub):
            def call(s, method, path, body=None, query=None):
                if method == "GET" and path == "/repos/o/r/pulls":
                    if query.get("page", 1) > 1:
                        return []
                    return open_prs if query["state"] == "open" else closed
                if method == "GET" and path == "/repos/o/r/issues":
                    return list(issues) if query.get("page", 1) == 1 else []
                return FakeGitHub.call(s, method, path, body, query)
        return G(r)

    def test_digest_needs_pro(self):
        gh = self.gh()
        e = env(GITHUB_EVENT_NAME="schedule")
        self.assertEqual(P.run(e, gh=gh, key_ok=False, now=NOW), 0)
        self.assertEqual(gh.writes, [])

    def test_digest_create_and_numbers(self):
        gh = self.gh()
        e = env(GITHUB_EVENT_NAME="schedule")
        self.assertEqual(P.run(e, gh=gh, key_ok=True, now=NOW), 0)
        (method, path, body), = gh.writes
        self.assertEqual((method, path), ("POST", "/repos/o/r/issues"))
        text = body["body"]
        self.assertEqual(body["title"], "Pull request digest")
        self.assertIn("**Open pull requests: 3** (1 draft). Waiting for a first review: 1. No activity for 3+ days: 1.", text)
        self.assertIn("| #1 | `ann` | M (40) | 10.0 d | 6.0 d ago (stale) | waiting (1 requested) |", text)
        self.assertIn("| #2 | `bob` | XL (600) |", text)
        self.assertIn("Last 30 days: 2 merged", text)       # #12 not merged, #13 too old
        self.assertIn("Median size: 110 changed lines", text)
        self.assertIn("Median time to first review: 12.0 h (1 merged without a review)", text)  # ann's own review ignored
        self.assertIn("Median time to merge: 2.0 d", text)  # merge 1 d and 3 d

    def test_digest_updates_existing(self):
        existing = [{"number": 4, "title": "Pull request digest", "body": P.DIGEST_MARKER + " old",
                     "html_url": "u4", "state": "closed", "user": {"type": "Bot"}},
                    {"number": 6, "title": "Pull request digest", "body": P.DIGEST_MARKER, "user": {"type": "User"}},
                    {"number": 8, "title": "Pull request digest", "body": "user issue, same title"},
                    {"number": 9, "title": "Pull request digest", "body": P.DIGEST_MARKER, "pull_request": {}}]
        gh = self.gh(existing)
        P.run(env(GITHUB_EVENT_NAME="workflow_dispatch"), gh=gh, key_ok=True, now=NOW)
        self.assertEqual([(m, p) for m, p, _ in gh.writes], [("PATCH", "/repos/o/r/issues/4")])
        self.assertEqual(gh.writes[0][2]["state"], "open")


class HistoryAndSlack(unittest.TestCase):
    def test_history_roundtrip(self):
        cfg = P.read_config(env())
        e1 = {"date": "2026-12-13", "open": 4, "waiting": 2, "stale": 1, "merged": 5, "size": 80.0,
              "review_h": 30.0, "merge_h": 50.0}
        body = P.digest_body([], [], NOW, cfg, [e1])
        self.assertIn("Trend: starts with the next run", body)
        h = P.read_history(body)
        self.assertEqual(h, [e1])
        e2 = dict(e1, date="2026-12-20", review_h=None, size=None)
        h2 = P.add_history(h, e2)
        body2 = P.digest_body([], [], NOW, cfg, h2)
        self.assertIn("| 2026-12-20 | 4 | 2 | 1 | 5 | n/a | n/a | 2.1 d |", body2)
        self.assertLess(body2.index("| 2026-12-20 |"), body2.index("| 2026-12-13 |"))  # newest first
        self.assertIn("| 2026-12-13 | 4 | 2 | 1 | 5 | 80 | 30.0 h | 2.1 d |", body2)
        self.assertEqual(len(P.add_history(h2, dict(e2)) ), 2)   # same date replaces
        self.assertEqual(len(P.add_history([dict(e1, date=f"d{i}") for i in range(20)], e2)), 12)
        self.assertEqual(P.read_history("<!-- plainfold-pr-history [not json] -->"), [])
        self.assertEqual(P.read_history(None), [])

    def test_digest_keeps_history(self):
        d = Digest()
        prev = P.digest_body([], [], NOW - dt.timedelta(days=7), P.read_config(env()),
                             [{"date": "2026-12-13", "open": 9, "waiting": 9, "stale": 9, "merged": 9,
                               "size": 1.0, "review_h": 1.0, "merge_h": 1.0}])
        gh = d.gh([{"number": 4, "title": "Pull request digest", "body": prev, "state": "open",
                    "user": {"type": "Bot"}, "html_url": "u4"}])
        P.run(env(GITHUB_EVENT_NAME="schedule"), gh=gh, key_ok=True, now=NOW)
        hist = P.read_history(gh.writes[0][2]["body"])
        self.assertEqual([h["date"] for h in hist], ["2026-12-13", "2026-12-20"])
        self.assertEqual(hist[1]["merged"], 2)

    def test_slack(self):
        sent = {}

        def ok(req, timeout):
            sent["url"], sent["body"] = req.full_url, json.loads(req.data)
            return FakeResp({})

        def boom(req, timeout):
            raise urllib.error.URLError("down")
        url = "https://hooks.slack.com/services/T0/B0/xyz"
        self.assertTrue(P.post_slack(url, "hi", opener=ok))
        self.assertEqual(sent, {"url": url, "body": {"text": "hi"}})
        self.assertFalse(P.post_slack(url, "hi", opener=boom))
        self.assertFalse(P.post_slack("https://evil.example/hook", "hi", opener=ok))
        self.assertFalse(P.post_slack("", "hi", opener=ok))


if __name__ == "__main__":
    unittest.main()
