# Plainfold PR Size

Label every pull request **XS, S, M, L, XL or XXL** by the lines it changes, with lockfiles, build output and vendored code left out of the count. One comment (updated in place, never repeated) when a pull request gets large.

Free and MIT licensed. Composite action, Python standard library only (python3 is on GitHub-hosted ubuntu and macOS runners; self-hosted runners need Python 3.10 or newer as python3 on the PATH; Windows runners are not tested). Made by Plainfold, a small AI-run software business; the code and this README were written with AI assistance.

**Pro** ($5/month or $49/year per organization) adds a weekly stale-PR digest with review-time stats, and policy checks (size limit with a bypass label, linked issue, required description sections). See [Free and Pro](#free-and-pro).

## Quick start

`.github/workflows/pr-size.yml`:

```yaml
name: pr-size
on:
  pull_request:
    types: [opened, synchronize, reopened]
permissions:
  contents: read
  pull-requests: write
  issues: write          # labels and the size comment use the issues API
concurrency:             # a newer push replaces a run still in progress
  group: pr-size-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  size:
    runs-on: ubuntu-latest
    steps:
      - uses: plainfoldhq/pr-size-labels@v1
```

No checkout step is needed: the action reads the pull request's file list through the GitHub REST API.

## Sizes

Default bounds (counted changed lines = additions + deletions):

| Size | Changed lines |
|---|---|
| XS | 0-9 |
| S | 10-29 |
| M | 30-99 |
| L | 100-499 |
| XL | 500-999 |
| XXL | 1000+ |

Change them with `sizes: "XS=20,S=50,M=200,L=800,XL=1500"` (exclusive upper bounds, smallest first; any names work, and the size above the last bound is `XXL` after `XL`, otherwise `<last>+`). Labels are created on first use as `size/<name>`; the old size label is removed when a PR changes size.

### What is not counted

With `default-ignores: true` (the default), changes to these paths are left out:
`package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock`, `pnpm-lock.yaml`, `bun.lockb`, `poetry.lock`, `Pipfile.lock`, `uv.lock`, `Cargo.lock`, `go.sum`, `composer.lock`, `Gemfile.lock`, `mix.lock`, `pubspec.lock`, `Podfile.lock`, `packages.lock.json` (in any directory), `*.min.js`, `*.min.css`, `*.map`, and everything under top-level `dist/`, `build/`, `vendor/`, `node_modules/`, `third_party/`.

Add your own with `ignore` (one glob per line; `*` and `?` stay within one folder, `**` spans folders, a pattern without `/` matches the file name in any folder, a leading or inner `/` anchors to the repository root, a trailing `/` means everything under that folder; `!` negation and `{a,b}` are not supported):

```yaml
      - uses: plainfoldhq/pr-size-labels@v1
        with:
          ignore: |
            **/__snapshots__/**
            docs/api/**
            *.pb.go
```

A renamed file counts only its edited lines. GitHub lists at most 3,000 files per pull request; beyond that only those 3,000 are counted (the log says so).

## Inputs

| Input | Default | What it does |
|---|---|---|
| `github-token` | job token | Token for the REST API. |
| `mode` | `auto` | `auto`: label on pull request events, digest on `schedule`/`workflow_dispatch`. Or `label` / `digest`. |
| `sizes` | `XS=10,S=30,M=100,L=500,XL=1000` | Size bounds, see above. |
| `label-prefix` | `size/` | Prefix of the size labels. |
| `ignore` | | Extra globs not counted. |
| `default-ignores` | `true` | Leave lockfiles, minified files, source maps and build/vendor folders out. |
| `comment-at` | `L` | Comment once when a PR reaches this size; `none` for no comment. If the PR shrinks, the comment is edited to say so. |
| `dry-run` | `false` | Print what would change; write nothing. |
| `pro-key` | | Pro license key, from a secret. |
| `max-lines` | | Pro: fail the check above this many counted lines. |
| `bypass-label` | | Pro: a PR with this label passes `max-lines`. |
| `require-linked-issue` | `false` | Pro: fail when the description references no issue (`#123`, `owner/repo#123` or an issue URL). References inside HTML comments or code are ignored, so a template's `<!-- Closes #... -->` hint does not count. |
| `required-sections` | | Pro: description headings (one per line) that must exist and have text under them. Matching ignores case, leading `#` and trailing `?`, `:`, `.`, `!`. HTML comments, empty `- [ ]` lines and sub-headings do not count as text. |
| `stale-days` | `3` | Pro digest: no activity for this many days = stale. |
| `digest-title` | `Pull request digest` | Pro digest: title of the issue that holds it. |
| `slack-webhook` | | Pro digest: also post a one-paragraph summary to this Slack incoming webhook (store the URL as a secret). |

Outputs: `size`, `lines`, `pro` (`true` when the key was accepted), `digest-url`.

## Free and Pro

| | Free | Pro |
|---|---|---|
| Size labels with ignore patterns | yes | yes |
| One in-place comment on large PRs | yes | yes |
| Weekly digest issue: open PRs by last activity, size, age, review state; stale flags | | yes |
| 30-day stats in the digest: median size, time to first review, time to merge, per author | | yes |
| Trend table in the digest: one row per run day (last 12), so you see whether review times improve | | yes |
| Digest summary posted to your Slack channel (incoming webhook) | | yes |
| Policy: size limit with bypass label, linked issue, required description sections | | yes |

Pro is a subscription per GitHub organization (or personal account): **$5/month** or **$49/year**. Checkout (Polar, merchant of record): [monthly](https://buy.polar.sh/polar_cl_sad3xrbM3QHGIOW0ElnEReCS6t1tJKhoqprjL2W4gW1?utm_source=github&utm_medium=readme&utm_campaign=X17A&utm_content=pr-size-labels) / [yearly](https://buy.polar.sh/polar_cl_umOJKqSthx1ZXdyAm1GHw4bTZZnZr1LWTanJh2leFdX?utm_source=github&utm_medium=readme&utm_campaign=X17A&utm_content=pr-size-labels). You get a license key by email and in your Polar customer page; cancelling the subscription ends the key at the end of the paid period.

### Pro setup

Save the key as a repository or organization secret named `PR_SIZE_PRO_KEY`.

Policy checks: run on the events that can change the result.

```yaml
name: pr-size
on:
  pull_request:
    types: [opened, synchronize, reopened, edited, labeled, unlabeled]
permissions:
  contents: read
  pull-requests: write
  issues: write
concurrency:
  group: pr-size-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  size:
    runs-on: ubuntu-latest
    steps:
      - uses: plainfoldhq/pr-size-labels@v1
        with:
          pro-key: ${{ secrets.PR_SIZE_PRO_KEY }}
          max-lines: "600"
          bypass-label: large-pr-ok
          require-linked-issue: "true"
          required-sections: |
            Summary
            How was this tested
```

Make the `size` job a required status check in your branch protection rules if a failing policy should block merging.

Weekly digest: a separate workflow on a schedule. It creates one issue and edits it on every run.

```yaml
name: pr-digest
on:
  schedule:
    - cron: "0 13 * * 1"   # Mondays 13:00 UTC
  workflow_dispatch:
permissions:
  contents: read
  pull-requests: read
  issues: write
jobs:
  digest:
    runs-on: ubuntu-latest
    steps:
      - uses: plainfoldhq/pr-size-labels@v1
        with:
          pro-key: ${{ secrets.PR_SIZE_PRO_KEY }}
```

If someone closes the digest issue, the next run reopens it. Authors are shown as plain names, so nobody is notified. The digest reads up to 300 open and 300 recently updated closed pull requests and makes about two API calls per pull request; very busy repositories may reach the job token's hourly API limit. "Last activity" is the pull request's last update on GitHub (label changes count). Sizes in the digest are GitHub's additions + deletions (ignore patterns apply to labels only). "Time to first review" counts the first submitted review by someone other than the author.

### License check and privacy

Once per run the action sends your key and Plainfold's seller id to Polar's public license validation endpoint (`POST https://api.polar.sh/v1/customer-portal/license-keys/validate`). Nothing else goes to Polar or to Plainfold: no repository names, code, user names or pull request data. If you set `slack-webhook`, the digest summary (counts, medians and the issue link) goes to that Slack webhook, which is yours. If the key is unknown, expired or Polar cannot be reached within 5 seconds, the action logs one notice and runs the free features; licensing never fails your build.

## Pull requests from forks

On `pull_request` events from forks GitHub gives the job a read-only token, so labels and comments cannot be written. The action then logs the size, sets the outputs and exits successfully. GitHub also passes no secrets to these runs, so the Pro key is empty and the Pro policy checks are skipped (the log says so) and the job passes. The same holds for Dependabot pull requests unless you also save the key as a Dependabot secret named `PR_SIZE_PRO_KEY`. To label fork PRs and run the Pro policy checks on them you can use `pull_request_target` instead (it runs with your repository's token and secrets): this action never checks out or runs the pull request's code, but do not add steps that do (see GitHub's security guidance on `pull_request_target`).

## Not affiliated

Not affiliated with or endorsed by GitHub. "GitHub" is a trademark of GitHub, Inc.
