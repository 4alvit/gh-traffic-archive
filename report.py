#!/usr/bin/env python3
"""Build a single offline HTML dashboard from the traffic archive + Cloudflare.

The archive is the only layer without a hosted UI, and the three layers are
otherwise unreachable without logging into three different consoles. This reads
what is already on disk and writes one self-contained page: no network, no
scripts from a CDN, no server needed to view it.

Usage:
    python3 report.py                     # Cloudflare numbers embedded if cached
    python3 report.py --cf-json cf.json   # include a Cloudflare snapshot
    python3 report.py --out report.html
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "traffic"

# Cloudflare Web Analytics "sites" are per hostname, not per path.
CF_SITES = [
    ("victron-venus.github.io", "Victron Venus site, docs portal, ESP installers", "manual"),
    ("ha-homelab.github.io", "DESLOC wiki (24 locales), zac93-esp32 installer", "manual"),
    ("4alvit.github.io", "Personal project pages", "manual"),
    ("2560801.xyz", "Cloudflare Workers and proxied hosts", "automatic"),
]


def esc(value: object) -> str:
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def load_archives() -> dict[str, dict]:
    docs = {}
    for path in sorted(DATA.glob("*.json")):
        if path.name == "summary.json":
            continue
        try:
            doc = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if isinstance(doc.get("repos"), dict):
            docs[doc.get("owner") or path.stem] = doc
    return docs


def daily_totals(docs: dict[str, dict]) -> dict[str, dict[str, int]]:
    """Sum views and clones per day across every repository."""
    days: dict[str, dict[str, int]] = {}
    for doc in docs.values():
        for entry in doc["repos"].values():
            for kind in ("views", "clones"):
                for day, row in entry.get(kind, {}).items():
                    slot = days.setdefault(day, {"views": 0, "clones": 0})
                    slot[kind] += int(row.get("count") or 0)
    return dict(sorted(days.items()))


def repo_rows(docs: dict[str, dict]) -> list[dict]:
    rows = []
    for owner, doc in docs.items():
        for name, entry in doc["repos"].items():
            views = sum(int(r.get("count") or 0) for r in entry.get("views", {}).values())
            clones = sum(int(r.get("count") or 0) for r in entry.get("clones", {}).values())
            cloners = sum(int(r.get("uniques") or 0) for r in entry.get("clones", {}).values())
            visitors = sum(int(r.get("uniques") or 0) for r in entry.get("views", {}).values())
            last = max(list(entry.get("views", {})) or [""])
            if not (views or clones):
                continue
            rows.append({"repo": name, "owner": owner, "views": views, "clones": clones,
                         "cloners": cloners, "visitors": visitors, "last": last})
    rows.sort(key=lambda r: (-r["cloners"], -r["clones"]))
    return rows


def load_cf(path: str | None) -> list[dict]:
    if not path:
        return []
    try:
        payload = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return []
    rows = payload if isinstance(payload, list) else payload.get("hosts", [])
    # Loopback is this machine's own verification requests, not a real audience.
    return [r for r in rows if not str(r.get("host", "")).startswith(("127.", "localhost"))]


def sparkline(values: list[int], width: int = 640, height: int = 90) -> str:
    if not values:
        return ""
    peak = max(values) or 1
    step = width / max(len(values) - 1, 1)
    points = " ".join(f"{i * step:.1f},{height - (v / peak) * (height - 8) - 4:.1f}"
                      for i, v in enumerate(values))
    return (f'<svg viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="daily trend, peak {peak}" class="spark">'
            f'<polyline points="{points}" fill="none" stroke="currentColor" stroke-width="2"/>'
            f'</svg>')


def bars(rows: list[dict], key: str, limit: int = 15) -> str:
    top = rows[:limit]
    peak = max((r[key] for r in top), default=1) or 1
    out = []
    for r in top:
        pct = r[key] / peak * 100
        out.append(
            f'<li><span class="lbl" title="{esc(r["repo"])}">{esc(r["repo"])}</span>'
            f'<span class="bar"><span style="width:{pct:.1f}%"></span></span>'
            f'<span class="num">{r[key]:,}</span></li>')
    return "<ul class='bars'>" + "".join(out) + "</ul>"


def build(cf_rows: list[dict]) -> str:
    docs = load_archives()
    daily = daily_totals(docs)
    rows = repo_rows(docs)
    days = list(daily)
    views_series = [daily[d]["views"] for d in days]
    clones_series = [daily[d]["clones"] for d in days]
    total_views = sum(views_series)
    total_clones = sum(clones_series)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    cf_block = ""
    if cf_rows:
        items = "".join(
            f'<tr><td>{esc(r.get("host",""))}</td><td class="num">{int(r.get("views",0)):,}</td>'
            f'<td class="num">{int(r.get("visitors",0)):,}</td></tr>'
            for r in cf_rows)
        cf_block = (f'<table class="grid"><thead><tr><th>Host</th>'
                    f'<th class="num">Views</th><th class="num">Visitors</th></tr></thead>'
                    f'<tbody>{items}</tbody></table>')
    else:
        cf_block = (
            '<p class="muted">Cloudflare numbers are not embedded in this build. '
            'The dashboard lives at '
            '<a href="https://dash.cloudflare.com/87f3e7b7a702222fde2209bf064b46bb/web-analytics">'
            'dash.cloudflare.com → Web Analytics</a>, one site per hostname below.</p>'
            '<table class="grid"><thead><tr><th>Hostname</th><th>Covers</th>'
            '<th>Injection</th></tr></thead><tbody>'
            + "".join(f'<tr><td><code>{esc(h)}</code></td><td>{esc(c)}</td>'
                      f'<td>{esc(m)}</td></tr>' for h, c, m in CF_SITES)
            + "</tbody></table>")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Page views — three layers</title>
<style>
:root {{ --bg:#fbfbf9; --fg:#18211f; --mut:#5d6b68; --line:#dde3e0; --accent:#0b7a63; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#0f1614; --fg:#e8f1ee; --mut:#93a5a1; --line:#26332f; --accent:#4dd6b0; }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:2.5rem 1.25rem 5rem; background:var(--bg); color:var(--fg);
  font:16px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif; }}
main {{ max-width:60rem; margin:0 auto; }}
h1 {{ font-size:1.6rem; margin:0 0 .25rem; letter-spacing:-.02em; }}
h2 {{ font-size:1.05rem; margin:2.6rem 0 .8rem; padding-bottom:.4rem;
  border-bottom:1px solid var(--line); font-weight:600; }}
p.sub, p.muted {{ color:var(--mut); font-size:.9rem; margin:.2rem 0 0; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(9rem,1fr));
  gap:.75rem; margin:1.5rem 0 0; }}
.card {{ border:1px solid var(--line); border-radius:.6rem; padding:.9rem 1rem; }}
.card .n {{ font-size:1.5rem; font-weight:600; font-variant-numeric:tabular-nums; }}
.card .k {{ color:var(--mut); font-size:.78rem; text-transform:uppercase;
  letter-spacing:.06em; }}
.spark {{ width:100%; height:auto; color:var(--accent); display:block; }}
.bars {{ list-style:none; margin:0; padding:0; font-size:.85rem; }}
.bars li {{ display:grid; grid-template-columns:minmax(7rem,15rem) 1fr 4.5rem;
  gap:.6rem; align-items:center; padding:.16rem 0; }}
.bars .lbl {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.bars .bar {{ background:var(--line); border-radius:3px; height:.65rem; overflow:hidden; }}
.bars .bar span {{ display:block; height:100%; background:var(--accent); border-radius:3px; }}
.bars .num {{ text-align:right; font-variant-numeric:tabular-nums; color:var(--mut); }}
table.grid {{ width:100%; border-collapse:collapse; font-size:.86rem; }}
table.grid th {{ text-align:left; font-weight:600; color:var(--mut); font-size:.76rem;
  text-transform:uppercase; letter-spacing:.05em; padding:.4rem .5rem;
  border-bottom:1px solid var(--line); }}
table.grid td {{ padding:.38rem .5rem; border-bottom:1px solid var(--line); }}
table.grid .num {{ text-align:right; font-variant-numeric:tabular-nums; }}
code {{ font-size:.85em; background:var(--line); padding:.1rem .3rem; border-radius:3px; }}
a {{ color:var(--accent); }}
.note {{ margin-top:2.5rem; font-size:.85rem; color:var(--mut);
  border-left:2px solid var(--line); padding-left:.9rem; }}
</style>
</head>
<body><main>
<h1>Page views across all published properties</h1>
<p class="sub">GitHub traffic archive through {esc(days[-1] if days else "—")} · built {esc(stamp)}</p>

<div class="cards">
  <div class="card"><div class="n">{total_clones:,}</div><div class="k">Clones</div></div>
  <div class="card"><div class="n">{total_views:,}</div><div class="k">Repo views</div></div>
  <div class="card"><div class="n">{len(rows):,}</div><div class="k">Active repos</div></div>
  <div class="card"><div class="n">{len(docs)}</div><div class="k">Owners</div></div>
</div>

<h2>Clone trend, last {len(days)} days</h2>
{sparkline(clones_series)}

<h2>Repo views trend</h2>
{sparkline(views_series)}

<h2>Most cloned repositories</h2>
{bars(rows, "cloners")}

<h2>Most viewed repositories</h2>
{bars(sorted(rows, key=lambda r: -r["views"]), "views")}

<h2>Cloudflare Web Analytics</h2>
{cf_block}

<h2>here.now</h2>
<p class="muted">Built-in analytics, per site, in the here.now account panel.
No public API for it, so it is not merged here.</p>

<p class="note">The archive covers public repositories only: traffic on a private repository is
visible to its owner and nobody else, so it would measure an audience of one.
Views count bots, README renders and previews. Clones plus unique cloners are the
more honest signal of real interest. Unique counts are per day, so summing 14 days
overcounts anyone who returned.</p>
</main></body></html>
"""


def main(argv: list[str]) -> int:
    out = HERE / "report.html"
    cf_path = None
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--out" and args:
            out = Path(args.pop(0))
        elif arg == "--cf-json" and args:
            cf_path = args.pop(0)
    html = build(load_cf(cf_path))
    out.write_text(html, encoding="utf-8")
    print(f"written {out} ({len(html):,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
