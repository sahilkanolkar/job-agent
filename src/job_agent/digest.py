"""Dashboard rendering (shared by the daily digest and the web app) and the daily notification."""
import html
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402
from job_agent.ats import DESC_SCHEMA  # noqa: E402
from job_agent.ingest import SIGNALS_SCHEMA  # noqa: E402
from job_agent.score import SCORES_SQL  # noqa: E402
from job_agent.triage import TRIAGE_SCHEMA  # noqa: E402

OUT = Path.home() / ".local" / "share" / "job-agent" / "dashboard" / "index.html"
LAST_RUN = Path.home() / ".local" / "state" / "job-agent" / "last_digest"
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--line:#e4e6ea;--ink:#1b1d21;--quiet:#646a73;--link:#0b5cd5;
--good:#1a7f37;--mid:#b26b00;--low:#8a8f98;--chip:#eef0f3;--new:#dbe8ff;--newink:#1d4ed8;--warn:#fde4e4;--warnink:#a11a1a}
@media (prefers-color-scheme:dark){:root{--bg:#121315;--card:#1c1e21;--line:#2c2f34;--ink:#e8e9eb;--quiet:#9aa0a8;
--link:#7db3ff;--good:#3a9d57;--mid:#c98a2b;--low:#6b717a;--chip:#2a2d32;--new:#1e3a8a;--newink:#dbe8ff;--warn:#5a1d1d;--warnink:#ffb4b4}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:20px 16px 48px}
h1{font-size:22px;margin:0}.sub{color:var(--quiet);font-size:13px;margin-top:2px}
.stats{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 6px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px 12px;font-size:13px}.stat b{font-size:15px;margin-right:4px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--quiet);margin:26px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:8px 0;display:flex;gap:12px}
.badge{flex:0 0 46px;height:46px;border-radius:10px;display:flex;flex-direction:column;align-items:center;justify-content:center;
font-weight:700;font-size:17px;color:#fff;line-height:1}.badge small{font-size:9px;font-weight:600;text-transform:uppercase;margin-top:3px;opacity:.9}
.pursue{background:var(--good)}.maybe{background:var(--mid)}.skip{background:var(--low)}
.body{min-width:0;flex:1}.title{font-weight:600}.title a{color:var(--link);text-decoration:none}
.meta{color:var(--quiet);font-size:13px}.verdict{margin:6px 0 4px}
.tag{display:inline-block;font-size:11px;font-weight:600;padding:1px 6px;border-radius:5px;margin-left:6px;vertical-align:2px}
.new{background:var(--new);color:var(--newink)}.warn{background:var(--warn);color:var(--warnink)}
.gaps{margin:4px 0 0;padding-left:18px;font-size:13px;color:var(--quiet)}.gaps li{margin:2px 0}
details{margin-top:6px;font-size:13px}summary{cursor:pointer;color:var(--link)}details p{margin:6px 0}
.plain{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:8px 0}
.empty{color:var(--quiet);font-size:14px}
form{display:inline}textarea{width:100%;min-height:80px;margin-top:8px;padding:8px;border-radius:8px;border:1px solid var(--line);
background:var(--bg);color:var(--ink);font:13px system-ui}
.btn{border:1px solid var(--line);background:var(--chip);color:var(--ink);border-radius:8px;padding:5px 12px;font-size:13px;cursor:pointer;margin:8px 6px 0 0}
.btn.go{background:var(--good);color:#fff;border-color:transparent}.btn.no{color:var(--warnink)}
.flash{background:var(--new);color:var(--newink);border-radius:8px;padding:8px 12px;margin:12px 0;font-size:14px}
"""


def esc(s):
    return html.escape(str(s if s is not None else ""))


def short_locations(loc, keep=3):
    parts = [p.strip() for p in re.split(r"[;,]", loc or "") if p.strip()]
    return ", ".join(parts) if len(parts) <= keep else ", ".join(parts[:keep]) + f" +{len(parts) - keep}"


def first_sentence(text):
    m = re.match(r"(.+?[.!?])(\s|$)", text or "")
    return m.group(1) if m else (text or "")


def link(url, text):
    return (f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'
            if url else esc(text))


def button(action, label, value=None, cls=""):
    v = f'<input type="hidden" name="action" value="{esc(value)}">' if value else ""
    return f'<form method="post" action="{esc(action)}">{v}<button class="btn {cls}">{esc(label)}</button></form>'


def connect():
    conn = tracker.connect()
    for sql in (DESC_SCHEMA, SIGNALS_SCHEMA, SCORES_SQL, TRIAGE_SCHEMA):
        conn.executescript(sql)
    return conn


def last_cut():
    if LAST_RUN.exists():
        return LAST_RUN.read_text().strip()
    return (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat(timespec="seconds")


def score_card(r, recent_cut, interactive):
    res = json.loads(r["result_json"])
    tags = ('<span class="tag new">NEW</span>' if r["at"] >= recent_cut else "") + \
           ('<span class="tag warn">UNVERIFIED</span>' if not r["verified"] else "")
    dq = [d["requirement_quote"] for d in res.get("hard_disqualifiers", [])]
    gaps = [g["requirement_quote"] for g in res.get("gaps", []) if g.get("severity") == "must_have"]
    shown = [("Disqualifier: " + q) for q in dq[:2]] + [q for q in gaps if q not in dq][:3]
    gap_html = "".join(f"<li>{esc(q[:120] + ('…' if len(q) > 120 else ''))}</li>" for q in shown)
    summary = res.get("summary", "")
    actions = (button(f"/decide/{r['id']}", "Approve", "approve", "go") +
               button(f"/decide/{r['id']}", "Reject", "reject", "no")) if interactive else ""
    return (f'<div class="card"><div class="badge {esc(r["recommendation"])}">{esc(r["fit_score"])}'
            f'<small>{esc(r["recommendation"])}</small></div><div class="body">'
            f'<div class="title">{link(r["url"], r["title"])}{tags}</div>'
            f'<div class="meta">{esc(r["company"])} · {esc(short_locations(r["location"]))} · #{esc(r["id"])}</div>'
            f'<div class="verdict">{esc(first_sentence(summary))}</div>'
            + (f'<ul class="gaps">{gap_html}</ul>' if gap_html else "")
            + f'<details><summary>Why</summary><p>{esc(summary)}</p></details>{actions}</div></div>')


def gather(conn):
    q = {}
    q["scored"] = conn.execute(
        """SELECT p.id, p.company, p.title, p.location, p.url, s.fit_score, s.recommendation,
                  s.verified, s.result_json, s.at
           FROM scores s JOIN postings p ON p.id = s.posting_id
           WHERE p.status = 'scored' ORDER BY s.fit_score DESC""").fetchall()
    q["needs_jd"] = conn.execute(
        """SELECT p.id, p.company, p.title, p.location, p.url, p.first_seen FROM postings p
           JOIN triage_results t ON t.posting_id = p.id AND t.decision = 'keep'
           LEFT JOIN job_descriptions d ON d.posting_id = p.id
           WHERE p.status = 'new' AND d.posting_id IS NULL ORDER BY p.id DESC""").fetchall()
    q["approved"] = conn.execute(
        "SELECT id, company, title, location, url FROM postings WHERE status = 'approved' "
        "ORDER BY updated_at DESC").fetchall()
    q["signals"] = conn.execute(
        "SELECT gmail_id, source, subject, url, received_at FROM signals WHERE reviewed = 0 "
        "ORDER BY received_at DESC").fetchall()
    q["applied"] = conn.execute(
        "SELECT company, title, status, updated_at FROM postings "
        "WHERE status IN ('applied', 'interviewing', 'offer') ORDER BY updated_at DESC").fetchall()
    q["counts"] = tracker.summary(conn)
    return q


def render(conn, recent_cut, interactive=False, flash=None):
    q = gather(conn)
    good = [r for r in q["scored"] if r["recommendation"] in ("pursue", "maybe")]
    skipped = [r for r in q["scored"] if r["recommendation"] == "skip"]
    stats = [(len(good), "worth a look"), (len(q["needs_jd"]), "need a description"),
             (len(q["approved"]), "approved"), (len(q["signals"]), "signals"),
             (len(q["applied"]), "applied"),
             (q["counts"].get("triaged_out", 0) + len(skipped), "filtered out")]
    p = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
         f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
         f"<title>Job agent</title><style>{CSS}</style></head><body><main>",
         f"<h1>Job agent</h1><div class='sub'>Updated {esc(datetime.now().strftime('%a %d %b, %H:%M'))}</div>",
         "<div class='stats'>" + "".join(f"<span class='stat'><b>{n}</b>{esc(t)}</span>" for n, t in stats) + "</div>"]
    if flash:
        p.append(f"<div class='flash'>{esc(flash)}</div>")

    p.append("<h2>Worth a look</h2>")
    p += [score_card(r, recent_cut, interactive) for r in good] or ["<p class='empty'>Nothing worth a look yet.</p>"]

    if q["approved"]:
        p.append("<h2>Approved</h2>")
        p += [f"<div class='plain'><div class='title'>{link(r['url'], r['title'])}</div>"
              f"<div class='meta'>{esc(r['company'])} · {esc(short_locations(r['location']))} · #{esc(r['id'])}</div>"
              + (button(f"/decide/{r['id']}", "Mark applied", "applied", "go") if interactive else "")
              + "</div>" for r in q["approved"]]

    if q["needs_jd"]:
        p.append("<h2>Need a job description</h2>")
        for r in q["needs_jd"]:
            new = '<span class="tag new">NEW</span>' if r["first_seen"] >= recent_cut else ""
            form = (f"<form method='post' action='/capture/{r['id']}' style='display:block'>"
                    f"<textarea name='text' placeholder='Open the job, press Cmd+A then Cmd+C, and paste here'></textarea>"
                    f"<button class='btn go'>Save and score</button></form>") if interactive else ""
            p.append(f"<div class='plain'><div class='title'>{link(r['url'], r['title'])}{new}</div>"
                     f"<div class='meta'>{esc(r['company'])} · {esc(short_locations(r['location']))} · #{esc(r['id'])}</div>"
                     f"{form}</div>")

    if q["signals"]:
        p.append("<h2>Signals to check</h2>")
        p += [f"<div class='plain'><div class='title'>{link(s['url'], s['subject'])}</div>"
              f"<div class='meta'>{esc(s['source'])} · {esc(s['received_at'][:10])}</div>"
              + (button(f"/signal/{s['gmail_id']}", "Mark checked") if interactive else "")
              + "</div>" for s in q["signals"]]

    if q["applied"]:
        p.append("<h2>Applied</h2>")
        p += [f"<div class='plain'><div class='title'>{esc(a['company'])} · {esc(a['title'])}</div>"
              f"<div class='meta'>{esc(a['status'])} · updated {esc(a['updated_at'][:10])}</div></div>"
              for a in q["applied"]]

    if skipped:
        p.append(f"<details><summary>Skipped by scoring ({len(skipped)})</summary>")
        p += [score_card(r, recent_cut, interactive) for r in skipped]
        p.append("</details>")
    p.append("</main></body></html>")
    return "".join(p), q, good


def build():
    conn = connect()
    recent_cut, started = last_cut(), tracker.now()
    page, q, good = render(conn, recent_cut)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(page, encoding="utf-8")
    new_good = [r for r in good if r["at"] >= recent_cut]
    new_needs = [r for r in q["needs_jd"] if r["first_seen"] >= recent_cut]
    parts = []
    if new_good:
        top = new_good[0]
        parts.append(f"{len(new_good)} new role(s) worth a look. Top: {top['company']}, "
                     f"{top['title'][:40]} ({top['fit_score']})")
    if new_needs:
        parts.append(f"{len(new_needs)} new role(s) need a description")
    msg = " · ".join(parts) or None
    LAST_RUN.parent.mkdir(parents=True, exist_ok=True)
    LAST_RUN.write_text(started)
    print("Dashboard:", OUT)
    print("Notify:", msg or "(nothing new)")
    return msg


if __name__ == "__main__":
    build()
