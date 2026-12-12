#!/usr/bin/env python3
"""Durably archive GitHub repository traffic (views/clones) before it expires.

Scope: **public repositories only**. Traffic on a private repository is visible
to its owner and to nobody else, so archiving it measures an audience of one
and then publishes an inventory of private infrastructure. Every repository's
visibility is resolved through the API (`GET /orgs/{owner}/repos` and
`GET /user/repos` return `visibility`/`private` per repository); private ones
are skipped by name count only, never collected and never named in the output.

GitHub's REST API only reports the last 14 days of traffic and keeps no
longer history, so a day that is not captured is gone permanently. This tool
upserts that trailing window into one JSON file per owner, keyed by ISO date.
Re-running is always safe:

  * upsert, never append: existing dates are corrected in place;
  * counts within a day are cumulative, so the larger of old/new wins and a
    truncated or partial response can never lower a stored value;
  * an incomplete newest day is simply refined by the next run;
  * a 403/404 for one repository is recorded in its meta and does not abort
    the run.

Usage:
    python3 snapshot.py                     # refresh all owners (public repositories)
    python3 snapshot.py --owner ha-homelab  # one owner
    python3 snapshot.py --summary           # offline report from the archive
    python3 snapshot.py --summary --days 7
    python3 snapshot.py --prune-private     # drop archived rows for private repos

Auth: set GITHUB_TOKEN (fine-grained PAT with Administration: read on the public
repositories of every owner) or fall back to the gh CLI session. Traffic
endpoints require push/Administration access per repository; without it they
return 403. The token never needs access to private repositories: they are
reported as skipped, never requested.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

DEFAULT_OWNERS = ["victron-venus", "ha-homelab", "open-ott-play", "4alvit"]
DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "traffic"
API_ROOT = "https://api.github.com"
WINDOW_DAYS = 14
USER_AGENT = "gh-traffic-archive/1.0"


class ApiError(Exception):
    def __init__(self, status: int, message: str, headers: dict | None = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.headers = headers or {}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- auth
def resolve_auth(require_token: bool = False) -> tuple[str | None, str]:
    """Return (token, mode). mode is 'token' or 'gh'."""
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        return token, "token"
    if require_token:
        sys.exit(
            "error: GITHUB_TOKEN is not set. Refusing to run, because without a "
            "token every traffic call would 403 and the archive would look "
            "empty. Add the TRAFFIC_TOKEN repository secret (see README)."
        )
    if shutil.which("gh"):
        return None, "gh"
    sys.exit("error: no GITHUB_TOKEN and no gh CLI available for authentication")


# --------------------------------------------------------------------------- http
def _http_json(path: str, token: str, retries: int = 3) -> dict | list:
    url = path if path.startswith("http") else API_ROOT + path
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = ApiError(exc.code, exc.read().decode("utf-8", "replace")[:300], dict(exc.headers))
            # 403 with the bucket drained is a rate limit, not a permissions bug.
            if exc.code == 403 and exc.headers.get("x-ratelimit-remaining") == "0":
                reset = int(exc.headers.get("x-ratelimit-reset") or 0)
                wait = max(1, min(reset - int(time.time()), 900)) if reset else 60
                last = err
                if attempt < retries:
                    print(f"    rate limit hit, sleeping {wait}s", file=sys.stderr)
                    time.sleep(wait)
                    continue
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                last = err
                time.sleep(2 ** attempt)
                continue
            raise err from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise ApiError(0, f"network error: {exc}") from None
    raise ApiError(0, f"exhausted retries: {last}")


def _gh_json(path: str, retries: int = 2) -> dict | list:
    url = path if path.startswith("http") else API_ROOT + path
    for attempt in range(retries + 1):
        proc = subprocess.run(
            ["gh", "api", url], capture_output=True, text=True, timeout=120
        )
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout)
            except json.JSONDecodeError:
                raise ApiError(0, "unparseable gh output") from None
        stderr = (proc.stderr or "").strip()
        match = re.search(r"\bHTTP (\d{3})\b", stderr)
        status = int(match.group(1)) if match else 0
        if status in (403, 404) and "rate limit" not in stderr.lower():
            raise ApiError(status, stderr.splitlines()[-1] if stderr else "unknown")
        if attempt < retries:
            time.sleep(2 ** attempt)
            continue
        raise ApiError(status, stderr.splitlines()[-1] if stderr else "unknown")
    raise ApiError(0, "unreachable")


def api(path: str, auth: tuple[str | None, str], retries: int = 3):
    token, mode = auth
    return _gh_json(path, retries) if mode == "gh" else _http_json(path, token or "", retries)


# --------------------------------------------------------------------------- repos
def repo_is_public(repo: dict) -> bool:
    """Visibility as the API reports it. Unknown counts as not public: the
    archive must never collect a repository it cannot prove is public."""
    visibility = str(repo.get("visibility") or "").strip().lower()
    if visibility:
        return visibility == "public"
    return repo.get("private") is False


def list_repos(owner: str, auth) -> list[dict]:
    """Non-archived repos for an owner, with their API-reported visibility.

    Falls back to /user/repos for a user account. The listing is also the
    visibility resolution: every repository object carries `visibility` and
    `private`, so no second call per repository is needed.
    """
    endpoints = [f"/orgs/{owner}/repos?per_page=100&type=all"]
    pages: list[dict] = []
    used_user_endpoint = False
    page = 1
    while True:
        endpoint = f"{endpoints[0]}&page={page}"
        try:
            data = api(endpoint, auth)
        except ApiError as exc:
            if page == 1 and exc.status == 404 and not used_user_endpoint:
                # owner is a user account, not an org
                used_user_endpoint = True
                endpoints = [f"/user/repos?per_page=100&affiliation=owner&visibility=all"]
                page = 1
                continue
            raise
        if not isinstance(data, list):
            break
        pages.extend(data)
        if len(data) < 100 or page >= 10:
            break
        page += 1
    repos = [
        repo for repo in pages
        if repo.get("full_name") and not repo.get("archived")
    ]
    return sorted(repos, key=lambda repo: repo["full_name"])


# --------------------------------------------------------------------------- archive
def load_owner(path: Path, owner: str) -> dict:
    if path.exists():
        doc = json.loads(path.read_text())
    else:
        doc = {"owner": owner, "repos": {}}
    doc.setdefault("owner", owner)
    doc.setdefault("repos", {})
    return doc


def entry_for(archive: dict, repo: str) -> dict:
    entry = archive["repos"].setdefault(repo, {})
    entry.setdefault("views", {})
    entry.setdefault("clones", {})
    entry.setdefault("meta", {})
    return entry


def upsert_window(archive: dict, repo: str, kind: str, payload: dict) -> tuple[int, int, bool]:
    """Merge one traffic response. Returns (new_days, corrected_days, changed).

    The beacon of truth is the day rows: a re-run that observes identical counts
    must not rewrite the file, or every scheduled run produces an empty commit.
    """
    rows = payload.get(kind) if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return (0, 0, False)
    entry = entry_for(archive, repo)
    days: dict = entry[kind]
    added = corrected = 0
    for row in rows:
        stamp = str(row.get("timestamp") or "")[:10]
        try:
            date.fromisoformat(stamp)
        except ValueError:
            continue  # malformed / future-dated: ignore rather than poison the archive
        count = int(row.get("count") or 0)
        uniques = int(row.get("uniques") or 0)
        prev = days.get(stamp)
        if prev is None:
            days[stamp] = {"count": count, "uniques": uniques}
            added += 1
            continue
        # Counts accumulate during the day; a later run can only see >= values.
        merged = {
            "count": max(int(prev.get("count") or 0), count),
            "uniques": max(int(prev.get("uniques") or 0), uniques),
        }
        if merged != prev:
            corrected += 1
        days[stamp] = merged
    changed = bool(added or corrected)
    # Only record a sync time when the archive actually moved, so an idle run
    # leaves the tree byte-identical and the workflow commits nothing.
    if changed or not entry["meta"].get("lastSyncedAt"):
        entry["meta"]["lastSyncedAt"] = utcnow()
    entry["meta"].pop("error", None)
    entry["meta"].pop("errorStatus", None)
    return (added, corrected, changed)


def snapshot(owners: list[str], data_dir: Path, auth) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)
    failures = 0
    collected_total = private_total = 0
    for owner in owners:
        print(f"[{owner}]")
        try:
            listed = list_repos(owner, auth)
        except ApiError as exc:
            print(f"  ! cannot list repositories: {exc}", file=sys.stderr)
            failures += 1
            continue
        public = [repo for repo in listed if repo_is_public(repo)]
        private = len(listed) - len(public)
        collected_total += len(public)
        private_total += private
        # Counts only: a private repository's name must not reach the run log.
        print(f"  {len(listed)} active repositories: {len(public)} public (collected), "
              f"{private} private (skipped)")
        repos = [repo["full_name"] for repo in public]
        path = data_dir / f"{owner}.json"
        archive = load_owner(path, owner)
        known = set(archive["repos"])
        added = corrected = 0
        denied = 0
        meta_changed = False
        for index, full in enumerate(repos, 1):
            for kind in ("views", "clones"):
                try:
                    payload = api(f"/repos/{full}/traffic/{kind}", auth)
                except ApiError as exc:
                    if exc.status in (403, 404):
                        denied += 1
                        meta = entry_for(archive, full)["meta"]
                        new_error = f"{kind}: HTTP {exc.status}"
                        if meta.get("error") != new_error or meta.get("errorStatus") != exc.status:
                            meta_changed = True
                        meta["error"] = new_error
                        meta["errorStatus"] = exc.status
                        continue
                    raise
                a, c, moved = upsert_window(archive, full, kind, payload)
                added += a
                corrected += c
                meta_changed = meta_changed or moved
            if index % 25 == 0:
                print(f"  … {index}/{len(repos)}")
        archive["windowDays"] = WINDOW_DAYS
        next_known = sorted(set(archive["repos"]) | known | set(repos))
        if archive.get("reposKnown") != next_known:
            archive["reposKnown"] = next_known
            meta_changed = True
        # An idle run must leave the file byte-identical: no timestamp drift, no
        # empty commit from the daily schedule.
        if meta_changed or not archive.get("updatedAt"):
            archive["updatedAt"] = utcnow()
        path.write_text(json.dumps(archive, indent=2, sort_keys=True) + "\n")
        note = f"  +{added} new day-rows, {corrected} corrected"
        if denied:
            note += f", {denied} denied (no push/admin access to a public repo)"
        print(f"{note} -> {path}")
    print(f"scope: public repositories only — {collected_total} collected, "
          f"{private_total} private repositories skipped (never requested)")
    return failures


# --------------------------------------------------------------------------- prune
def prune_private(data_dir: Path, owners: list[str], auth) -> tuple[int, int]:
    """Delete archived rows for repositories the API now reports as private.

    The daily snapshot only skips private repositories; it never deletes stored
    days, because a transient API answer must not destroy history. Bringing the
    files in line is therefore an explicit, local operation. A repository that
    the API cannot be asked about (403/404 — deleted, renamed, or invisible to
    this token) keeps its rows: absence of evidence is not evidence of privacy.

    Returns (private repositories removed, day-rows removed). Names are not
    printed, for the same reason the snapshot does not print them.
    """
    removed_repos = removed_rows = 0
    for owner in owners:
        path = data_dir / f"{owner}.json"
        if not path.exists():
            continue
        archive = load_owner(path, owner)
        private: list[str] = []
        for full in sorted(archive["repos"]):
            try:
                repo = api(f"/repos/{full}", auth)
            except ApiError as exc:
                if exc.status in (403, 404):
                    continue
                raise
            if not repo_is_public(repo):
                private.append(full)
        rows = 0
        for full in private:
            entry = archive["repos"].pop(full)
            rows += sum(len(entry.get(kind) or {}) for kind in ("views", "clones"))
        if not private:
            print(f"[{owner}] 0 private repositories archived")
            continue
        known = archive.get("reposKnown")
        if isinstance(known, list):
            archive["reposKnown"] = [name for name in known if name not in private]
        archive["updatedAt"] = utcnow()
        path.write_text(json.dumps(archive, indent=2, sort_keys=True) + "\n")
        removed_repos += len(private)
        removed_rows += rows
        print(f"[{owner}] pruned {len(private)} private repositories, {rows} day-rows "
              f"({len(archive['repos'])} public repositories left)")
    return removed_repos, removed_rows


# --------------------------------------------------------------------------- report
def read_archives(data_dir: Path) -> dict[str, dict]:
    docs = {}
    for path in sorted(data_dir.glob("*.json")):
        if path.name == "summary.json":
            continue
        try:
            doc = json.loads(path.read_text())
        except json.JSONDecodeError:
            print(f"! skipping unreadable {path}", file=sys.stderr)
            continue
        if isinstance(doc.get("repos"), dict):
            docs[doc.get("owner") or path.stem] = doc
    return docs


def window_totals(entry: dict, days: int) -> dict:
    stamps = sorted(set(entry.get("clones", {})) | set(entry.get("views", {})))
    tail = stamps[-days:] if days > 0 else stamps
    clones = uniques = views = view_uniques = 0
    for stamp in tail:
        c = entry.get("clones", {}).get(stamp, {})
        v = entry.get("views", {}).get(stamp, {})
        clones += int(c.get("count") or 0)
        uniques += int(c.get("uniques") or 0)
        views += int(v.get("count") or 0)
        view_uniques += int(v.get("uniques") or 0)
    return {
        "days": len(tail),
        "first": tail[0] if tail else None,
        "last": tail[-1] if tail else None,
        "clones": clones,
        "uniqueClonersPerDaySum": uniques,
        "views": views,
        "uniqueVisitorsPerDaySum": view_uniques,
    }


def build_summary(data_dir: Path, days: int = WINDOW_DAYS) -> dict:
    docs = read_archives(data_dir)
    owners: dict[str, dict] = {}
    rows = []
    for owner, doc in docs.items():
        repos = doc.get("repos", {})
        totals = {"repos": len(repos), "clones": 0, "uniqueClonersPerDaySum": 0,
                  "views": 0, "uniqueVisitorsPerDaySum": 0, "first": None, "last": None}
        errors = 0
        for name, entry in repos.items():
            if entry.get("meta", {}).get("error"):
                errors += 1
            t = window_totals(entry, days)
            for key in ("clones", "uniqueClonersPerDaySum", "views", "uniqueVisitorsPerDaySum"):
                totals[key] += t[key]
            if t["first"] and (totals["first"] is None or t["first"] < totals["first"]):
                totals["first"] = t["first"]
            if t["last"] and (totals["last"] is None or t["last"] > totals["last"]):
                totals["last"] = t["last"]
            if t["clones"] or t["views"]:
                rows.append({"repo": name, **t})
        totals["reposWithErrors"] = errors
        owners[owner] = totals
    grand = {key: sum(o[key] for o in owners.values())
             for key in ("repos", "clones", "uniqueClonersPerDaySum", "views", "uniqueVisitorsPerDaySum")}
    rows.sort(key=lambda r: (-r["uniqueClonersPerDaySum"], -r["clones"], r["repo"]))
    summary = {
        "generatedAt": utcnow(),
        "windowDays": days,
        "note": "uniques are per-day unique actors; summing days overcounts people",
        "totals": grand,
        "owners": owners,
        "topRepos": rows[:25],
    }
    path = data_dir / "summary.json"
    # Preserve the previous timestamp when only generatedAt would differ, so an
    # idle run does not dirty the tree and produce an empty commit.
    try:
        previous = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        previous = None
    if isinstance(previous, dict):
        comparable_new = {k: v for k, v in summary.items() if k != "generatedAt"}
        comparable_old = {k: v for k, v in previous.items() if k != "generatedAt"}
        if comparable_new == comparable_old and previous.get("generatedAt"):
            summary["generatedAt"] = previous["generatedAt"]
    path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def print_table(data_dir: Path, days: int) -> int:
    docs = read_archives(data_dir)
    if not docs:
        print(f"error: no archives in {data_dir}", file=sys.stderr)
        return 1
    rows = []
    for owner, doc in docs.items():
        for name, entry in doc.get("repos", {}).items():
            t = window_totals(entry, days)
            rows.append({"repo": name, **t, "error": entry.get("meta", {}).get("error")})
    rows.sort(key=lambda r: (-r["uniqueClonersPerDaySum"], -r["clones"], r["repo"]))
    print(f"{'repository':46} {'days':>4} {'clones':>8} {'uniq':>6} {'views':>7}  last")
    shown = 0
    for row in rows:
        if not (row["clones"] or row["views"]):
            continue
        shown += 1
        flag = " !" if row["error"] else ""
        print(f"{row['repo'][:46]:46} {row['days']:4} {row['clones']:8} "
              f"{row['uniqueClonersPerDaySum']:6} {row['views']:7}  {row['last'] or '-'}{flag}")
    total = {key: sum(r[key] for r in rows) for key in
             ("clones", "uniqueClonersPerDaySum", "views", "uniqueVisitorsPerDaySum")}
    stale = max((r["last"] for r in rows if r["last"]), default=None)
    print(f"\n{len(rows)} repos tracked, {shown} with activity in the last {days} archived days")
    print(f"{total['clones']} clones ({total['uniqueClonersPerDaySum']} per-day unique cloners), "
          f"{total['views']} views ({total['uniqueVisitorsPerDaySum']} per-day unique visitors)")
    print(f"latest archived day: {stale or '-'}   (GitHub keeps only {WINDOW_DAYS} days)")
    print(f"scope: public repositories only ({len(rows)} of them; private repositories are not archived)")
    return 0


# --------------------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--owner", action="append", metavar="OWNER",
                    help=f"limit to one owner (repeatable); default {', '.join(DEFAULT_OWNERS)}")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    ap.add_argument("--summary", action="store_true", help="print a report from the archive, no network")
    ap.add_argument("--prune-private", action="store_true",
                    help="delete archived rows for repositories the API reports as private")
    ap.add_argument("--days", type=int, default=WINDOW_DAYS, help="window for reports (default 14)")
    ap.add_argument("--require-token", action="store_true", help="fail if GITHUB_TOKEN is unset")
    ap.add_argument("--no-summary-file", action="store_true", help="skip rewriting summary.json")
    args = ap.parse_args(argv)

    if args.summary:
        return print_table(args.data_dir, args.days)

    owners = args.owner or DEFAULT_OWNERS
    unknown = [o for o in owners if o not in DEFAULT_OWNERS]
    if unknown:
        print(f"note: owners not in defaults: {', '.join(unknown)}", file=sys.stderr)

    if args.prune_private:
        auth = resolve_auth(args.require_token)
        print(f"auth: {'GITHUB_TOKEN' if auth[1] == 'token' else 'gh CLI'}   data: {args.data_dir}")
        repos, rows = prune_private(args.data_dir, owners, auth)
        print(f"pruned {repos} private repositories and {rows} day-rows; the archive is "
              f"public repositories only")
        if not args.no_summary_file:
            build_summary(args.data_dir, args.days)
        return 0

    auth = resolve_auth(args.require_token)
    print(f"auth: {'GITHUB_TOKEN' if auth[1] == 'token' else 'gh CLI'}   data: {args.data_dir}")
    failures = snapshot(owners, args.data_dir, auth)
    if not args.no_summary_file:
        build_summary(args.data_dir, args.days)
    print()
    print_table(args.data_dir, args.days)
    if failures:
        print(f"\n{failures} owner(s) failed; see errors above", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
