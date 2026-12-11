# gh-traffic-archive

A durable, automatically-updated archive of GitHub repository traffic for
`victron-venus`, `ha-homelab`, `open-ott-play` and `4alvit`.

GitHub's API exposes **only the last 14 days** of traffic
(`GET /repos/{owner}/{repo}/traffic/views` and `/traffic/clones`) and has no
longer-history endpoint. Anything older than 14 days is permanently gone. This
repo keeps copying that rolling window into date-keyed JSON, once a day, so the
history survives.

> Private repo: it aggregates cross-owner data, so it is not public.

## What gets stored

```
traffic/victron-venus.json   ┐
traffic/ha-homelab.json      │ one file per owner:
traffic/open-ott-play.json   │ { "owner", "repos": { full_name: { "views": {YYYY-MM-DD: {count, uniques}},
traffic/4alvit.json          ┘                                          "clones": {...}, "meta": {...} } } }
traffic/summary.json         ┘ small rollup: totals, per-owner, top 25 repos
```

Only dates are keyed, so a repo renamed or transferred keeps its old rows under
the old name and starts a fresh series under the new one. Ran-but-denied repos
carry `meta.error` (e.g. `views: HTTP 403`) instead of a silent zero.

`summary.json` is derived data; delete it any time, it is rebuilt each run.

## How to read the numbers

* **clones / views** — total events in the window.
* **uniques** — *unique actors per day*. GitHub reports them per day, so summing
  14 days counts a person who cloned on 3 days three times. Treat the sums as
  an upper bound on reach, not a headcount.
* **Views are not people.** Web views include bots, previews, README renders and
  scanners. **Clones + unique cloners** are the more honest signal of real
  interest. Use views only as a rough relative comparison between repos.

## Daily automation

`.github/workflows/snapshot.yml` runs at **03:17 UTC** every day (deliberately
after 00:30 UTC, once the previous day is closed and finalised) and on
`workflow_dispatch`. It:

1. fails loudly if the `TRAFFIC_TOKEN` secret is missing/empty — this repo never
   records "all zeros because auth was broken";
2. runs `python3 snapshot.py --require-token`, which upserts the trailing window;
3. commits `traffic/` with `[skip ci]` in the message;
4. `git pull --rebase` + retry before pushing, so a manual dispatch overlapping
   the cron cannot lose either run's data.

`concurrency` prevents two runs from collecting at the same time.

A run that observes no change writes nothing: the sync timestamps are only
refreshed when a day row is added or corrected, so an idle schedule produces no
commit instead of one timestamp-only commit per day. If you change the merge
logic, keep that property — replaying identical data through `upsert_window`
must report zero changes.

### Why a PAT and not the workflow's own token

`GITHUB_TOKEN` is scoped to the repository the workflow runs in. Reading another
repo's traffic needs push/Administration access *to that repo*, so a central
archive repo can never use `GITHUB_TOKEN` to read 113 repos — every call would
403. A **fine-grained PAT** (or a GitHub App installation token) with
`Administration: read` on all four owners is required. Traffic endpoints use a
separate rate-limit bucket (5000/hour); ~460 calls per run is comfortable.

## Setup (one time, by the repo owner)

1. Create a fine-grained PAT:
   **<https://github.com/settings/personal-access-tokens/new>**

   | Field | Value |
   | --- | --- |
   | Token name | `gh-traffic-archive` |
   | Expiration | 90 days (set a calendar reminder; see rotation below) |
   | Resource owner | one token can cover orgs you administer — create it under **your user account** and grant each org |
   | Repository access | **All repositories** for each owner, or explicitly select the 4 owners |
   | Permissions → Repository → **Administration** | **Read-only** (this is what unlocks `/traffic/*`) |
   | Everything else | No access |

   Owners to cover: `victron-venus`, `ha-homelab`, `open-ott-play`, `4alvit`.
   For an org you must first approve the request (org **Settings → Personal
   access tokens → Pending requests**, or set the policy to allow fine-grained
   PATs). Public repos also work with `Administration: read` only; no `repo`
   scope (contents) is needed.

2. Add it as a repository secret named **`TRAFFIC_TOKEN`**:
   **<https://github.com/4alvit/gh-traffic-archive/settings/secrets/actions/new>**
   → *New repository secret* → Name `TRAFFIC_TOKEN` → paste the `github_pat_…`
   value → *Add secret*.

   CLI equivalent (reads from stdin, never from argv/history):

   ```bash
   gh secret set TRAFFIC_TOKEN --repo 4alvit/gh-traffic-archive < /dev/stdin
   # paste the token, then Ctrl-D
   ```

3. Run it once by hand to confirm: **Actions → traffic snapshot → Run workflow**
   (<https://github.com/4alvit/gh-traffic-archive/actions/workflows/snapshot.yml>).
   A good run ends with a `snapshot: YYYY-MM-DD traffic upsert [skip ci]` commit
   and a table in the job summary.

**Rotation reminder (every 90 days):** create the replacement PAT, update the
secret, then revoke the old one. If the secret expires, the workflow fails at
the "Require the traffic token" / snapshot step — it does not corrupt the
archive, and the gap is exactly the days it was down (recoverable only within
GitHub's 14-day window). To catch that, enable failure notifications for this
repo (Watch → Custom → Actions).

## Run locally

```bash
# report from the checked-in archive; no network, no token
python3 snapshot.py --summary
python3 snapshot.py --summary --days 7

# refresh all owners (needs a PAT with Administration:read)
export GITHUB_TOKEN=github_pat_...        # or rely on an authenticated gh CLI
python3 snapshot.py
python3 snapshot.py --require-token       # fail instead of silently 403-ing
python3 snapshot.py --owner ha-homelab    # one owner
```

Standard library only; Python 3.10+. Auth resolution: `GITHUB_TOKEN` (or
`GH_TOKEN`) first, then the `gh` CLI session. A token is never written to disk,
logged, or committed.

## Viewing the numbers

The archive is the one layer with no hosted dashboard, so `report.py` renders a
single self-contained page — no server, no CDN, no network:

```bash
python3 report.py                          # from the checked-in archive
python3 report.py --cf-json cf-hosts.json  # embed a Cloudflare snapshot
open report.html                           # macOS
```

`report.html` is generated, not committed. To embed Cloudflare numbers, pass a
JSON list of `{"host", "views", "visitors"}` objects; without it the page lists
the four Cloudflare sites and links to the dashboard instead. Loopback hosts are
filtered out — those hits are local verification, not an audience.

The daily workflow also builds the page into the job summary, so a fresh status
is visible in the Actions run without a local checkout. It does not upload it as
an artifact: this account is at its artifact storage quota.

If you want a shareable URL instead of a local file, publish `report.html` to
here.now — but note the data includes private repositories, so it must not be
public without a password.

## Known limitations

* **14-day cliff.** Any downtime longer than 14 days permanently loses the
  missing days. Nothing can backfill them.
* **Scheduled workflows auto-disable after 60 days of repository inactivity.**
  GitHub disables `schedule` triggers in repos with no commits/PRs for 60 days.
  This repo commits on most days, which resets the clock — but *only if runs
  keep succeeding*. After a long failure (e.g. an expired PAT) or a very quiet
  period, re-enable the workflow from the Actions tab. `workflow_dispatch`
  works as a manual fallback as long as the account can start hosted jobs (see
  the billing note below).
* **Runs are billed to the account.** This repository is private, so every
  GitHub-hosted run is charged against the account's Actions minutes and
  spending limit. If a payment fails or the limit is reached, GitHub refuses to
  start the job: the run finishes in a few seconds with **zero steps** and the
  annotation *"The job was not started because recent account payments have
  failed or your spending limit needs to be increased"*. No dispatch, retry, or
  workflow edit bypasses that — fix the billing, then recover the gap with
  `python3 snapshot.py` locally while the days are still inside the 14-day
  window. Public repositories are unaffected; self-hosted labels still start.
* **Per-day uniques are not people.** See "How to read the numbers".
* **Renames/transfers** start a new key; old rows are kept under the old name.
* **Archived repos are skipped** when listing (their traffic is frozen anyway).
* **One token, four owners.** A repo owned by an account outside those four is
  simply not covered. Adding an owner = add it to `DEFAULT_OWNERS` and grant the
  PAT access.
* Data is only as complete as the days the job actually ran. The commit history
  of this repo is therefore also the run log — a missing date means a missing
  run.
