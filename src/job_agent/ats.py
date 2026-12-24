"""Collect postings and full descriptions from public job-board feeds (Ashby, Greenhouse)."""
import html
import json
import re
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402

# company: (system, board name). Only boards confirmed to be public feeds.
BOARDS = {
    "OpenAI": ("ashby", "openai"),
    "Cohere": ("ashby", "cohere"),
    "1Password": ("ashby", "1password"),
    "Snyk": ("ashby", "snyk"),
    "Stripe": ("greenhouse", "stripe"),
    "Tailscale": ("greenhouse", "tailscale"),
}
IN_SCOPE = re.compile(r"\b(canada|canadian|toronto|ontario|waterloo|gta|tor)\b", re.I)

DESC_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_descriptions (
    posting_id INTEGER PRIMARY KEY REFERENCES postings(id),
    text       TEXT NOT NULL,
    source     TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
"""


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, d):
        self.parts.append(d)

    def handle_endtag(self, tag):
        if tag in ("p", "li", "br", "div", "h1", "h2", "h3", "h4", "ul"):
            self.parts.append("\n")


def html_to_text(raw):
    p = _Text()
    p.feed(html.unescape(raw or ""))
    text = "".join(p.parts)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "job-agent (personal use)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def ashby(board):
    for j in _get(f"https://api.ashbyhq.com/posting-api/job-board/{board}")["jobs"]:
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        country = ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""
        yield {
            "id": j["id"], "title": j["title"], "url": j.get("jobUrl"),
            "location": "; ".join(x for x in locs if x),
            "scope_text": " ".join(locs + [country]),
            "description": j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
        }


def greenhouse(board):
    for j in _get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")["jobs"]:
        loc = (j.get("location") or {}).get("name") or ""
        yield {
            "id": j["id"], "title": j["title"], "url": j.get("absolute_url"),
            "location": loc, "scope_text": loc,
            "description": html_to_text(j.get("content")),
        }


FETCHERS = {"ashby": ashby, "greenhouse": greenhouse}


def run():
    conn = tracker.connect()
    conn.executescript(DESC_SCHEMA)
    for company, (system, board) in BOARDS.items():
        try:
            jobs = list(FETCHERS[system](board))
        except Exception as e:  # one broken board must not stop the others
            print(f"{company:<10} ERROR {e}")
            continue
        in_scope = [j for j in jobs if IN_SCOPE.search(j["scope_text"])]
        new = 0
        for j in in_scope:
            pid = tracker.add_posting(
                conn, company=company, title=j["title"], location=j["location"],
                url=j["url"], url_key=f"{system}:{board}:{j['id']}", source=system,
            )
            if pid and j["description"]:
                conn.execute("INSERT OR IGNORE INTO job_descriptions VALUES (?, ?, ?, ?)",
                             (pid, j["description"], system, tracker.now()))
                conn.commit()
            new += bool(pid)
        print(f"{company:<10} {len(jobs):>4} jobs | {len(in_scope):>3} in Canada | {new:>3} new")
    print("Tracker:", tracker.summary(conn))


if __name__ == "__main__":
    run()
