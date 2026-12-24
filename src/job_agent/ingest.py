"""Collect postings from alert emails into the tracker. Read-only on Gmail."""
import base64
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402
from job_agent.gmail_client import get_service, label_id  # noqa: E402

SOURCES = {
    "jobalerts-noreply@linkedin.com": "linkedin",
    "noreply@recruiting.facebook.com": "meta",
    "donotreply@email.careers.microsoft.com": "microsoft",
    "applejobs@email.apple.com": "apple",
}
LI_JOB = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)")
MS_JOB = re.compile(r"microsoft\.eightfold\.ai/careerhub/explore/jobs/(\d+)")
META_SEARCH = re.compile(r"https://www\.metacareers\.com/jobsearch/[^\s\"']*")

SIGNALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    gmail_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    subject     TEXT,
    url         TEXT,
    received_at TEXT NOT NULL,
    reviewed    INTEGER NOT NULL DEFAULT 0
);
"""


class _Doc(HTMLParser):
    """Flattens HTML into ('text', s) and ('link', href, text) items, in order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items, self._href, self._buf = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._buf = dict(attrs).get("href") or "", []

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.items.append(("link", self._href, " ".join(self._buf)))
            self._href = None

    def handle_data(self, data):
        d = " ".join(data.split())
        if not d:
            return
        if self._href is not None:
            self._buf.append(d)
        else:
            self.items.append(("text", d))


def parse_linkedin(html):
    doc = _Doc()
    doc.feed(html)
    items, out, seen = doc.items, [], set()
    for i, it in enumerate(items):
        if it[0] != "link":
            continue
        m, title = LI_JOB.search(it[1]), it[2].strip()
        if not m or not title or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        company = location = None
        for nxt in items[i + 1:i + 5]:
            if nxt[0] == "link" and LI_JOB.search(nxt[1]):
                break
            text = nxt[1] if nxt[0] == "text" else nxt[2]
            if " · " in text:
                company, _, location = (s.strip() for s in text.partition(" · "))
                break
        out.append({
            "job_id": m.group(1),
            "title": title,
            "company": company or "(unparsed)",
            "location": location,
            "url": f"https://www.linkedin.com/jobs/view/{m.group(1)}/",
            "parsed_ok": company is not None,
        })
    return out


def parse_microsoft(html):
    doc = _Doc()
    doc.feed(html)
    items, out, seen = doc.items, [], set()
    for i, it in enumerate(items):
        if it[0] != "link":
            continue
        m, title = MS_JOB.search(it[1]), it[2].strip()
        if not m or not title or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        locations = []
        for nxt in items[i + 1:]:
            if nxt[0] == "link":
                break
            locations.append(nxt[1])
        out.append({
            "job_id": m.group(1),
            "title": title,
            "company": "Microsoft",
            "location": "; ".join(locations) or None,
            "url": f"https://microsoft.eightfold.ai/careerhub/explore/jobs/{m.group(1)}",
            "parsed_ok": True,
        })
    return out


PARSERS = {"linkedin": parse_linkedin, "microsoft": parse_microsoft}


def _html_parts(payload):
    if payload.get("mimeType") == "text/html" and payload["body"].get("data"):
        yield base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
    for p in payload.get("parts", []):
        yield from _html_parts(p)


def _sender(headers):
    raw = headers.get("From", "")
    m = re.search(r"<([^>]+)>", raw)
    return (m.group(1) if m else raw).strip().lower()


def _all_message_ids(svc, lid):
    ids, token = [], None
    while True:
        res = svc.users().messages().list(userId="me", labelIds=[lid], pageToken=token).execute()
        ids += [m["id"] for m in res.get("messages", [])]
        token = res.get("nextPageToken")
        if not token:
            return ids


def run():
    svc = get_service()
    conn = tracker.connect()
    conn.executescript(SIGNALS_SCHEMA)
    totals = {"emails": 0, "new_postings": 0, "duplicates": 0, "signals": 0, "unparsed": 0}

    for mid in _all_message_ids(svc, label_id(svc, "Alerts")):
        if conn.execute("SELECT 1 FROM processed_emails WHERE gmail_id = ?", (mid,)).fetchone():
            continue
        msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
        headers = {h["name"]: h["value"] for h in msg["payload"]["headers"]}
        frm, subject = _sender(headers), headers.get("Subject", "")
        received = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, timezone.utc).isoformat(timespec="seconds")
        html = "".join(_html_parts(msg["payload"]))
        source, found = SOURCES.get(frm), 0

        if source in PARSERS:
            parsed = PARSERS[source](html)
            stated = re.match(r"(\d+) new job", subject)
            if stated and int(stated.group(1)) > len(parsed):
                conn.execute(
                    "INSERT OR IGNORE INTO signals (gmail_id, source, subject, url, received_at) VALUES (?, ?, ?, ?, ?)",
                    (mid, source, f"{subject} (email listed {len(parsed)})", None, received),
                )
                totals["signals"] += 1
            for p in parsed:
                pid = tracker.add_posting(
                    conn, company=p["company"], title=p["title"], location=p["location"],
                    url=p["url"], url_key=f"{source}:{p['job_id']}", source=source,
                    gmail_id=mid, notes=None if p["parsed_ok"] else "company/location not parsed",
                )
                if pid:
                    found += 1
                else:
                    totals["duplicates"] += 1
                if not p["parsed_ok"]:
                    totals["unparsed"] += 1
        else:
            m = META_SEARCH.search(html) if source == "meta" else None
            conn.execute(
                "INSERT OR IGNORE INTO signals (gmail_id, source, subject, url, received_at) VALUES (?, ?, ?, ?, ?)",
                (mid, source or f"unknown:{frm}", subject, m.group(0) if m else None, received),
            )
            totals["signals"] += 1

        conn.execute("INSERT INTO processed_emails VALUES (?, ?, ?)", (mid, tracker.now(), found))
        conn.commit()
        totals["emails"] += 1
        totals["new_postings"] += found
        print(f"{source or 'unknown'}: {subject[:60]!r} -> {found} new posting(s)")

    print("Totals:", totals)
    print("Tracker:", tracker.summary(conn))


if __name__ == "__main__":
    run()
