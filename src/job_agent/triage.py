"""Stage-1 triage. Location is checked in code; the local model judges title and company only."""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402

OLLAMA = "http://localhost:11434/api/chat"
RULES = tracker.CAREER_DATA / "triage" / "rules.yaml"
LABELS = tracker.CAREER_DATA / "triage" / "labels_2026-12-23.yaml"
DEFAULT_MODEL = "qwen3:14b"
TIMEOUT_S = 120
SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["keep", "discard"]},
        "rule": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["decision", "rule", "reason"],
}
SYSTEM = """You triage job postings for one candidate using ONLY the rules below.
You are given the job TITLE and COMPANY only. Do not guess what the job description says.
Put the rule you applied in "rule". Keep "reason" to one sentence.

RULES:
{rules}"""
TRIAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS triage_results (
    posting_id INTEGER PRIMARY KEY REFERENCES postings(id),
    model      TEXT NOT NULL,
    decision   TEXT NOT NULL CHECK (decision IN ('keep', 'discard')),
    rule       TEXT,
    reason     TEXT,
    at         TEXT NOT NULL
);
"""

# Deterministic location check. Any one acceptable location is enough.
LOCAL = re.compile(r"\b(toronto|greater toronto|gta|ontario|waterloo|mississauga|markham|tor)\b", re.I)


def location_ok(location):
    """True if any listed location is the GTA/Ontario or remote within Canada. Unknown counts as OK."""
    if not location or not location.strip():
        return True
    if LOCAL.search(location):
        return True
    for part in location.split(";"):
        p = part.strip().lower()
        if "canada" in p and ("remote" in p or p in ("canada", "ca")):
            return True
    return False


def classify(model, rules_text, posting):
    body = {
        "model": model, "stream": False, "format": SCHEMA,
        "options": {"temperature": 0, "num_predict": 400},
        "messages": [
            {"role": "system", "content": SYSTEM.format(rules=rules_text)},
            {"role": "user", "content": f"Title: {posting['title']}\nCompany: {posting['company']}"},
        ],
    }
    if model.startswith(("qwen3:", "qwen3.5", "qwen3.6", "gemma4")):
        body["think"] = False  # thinking loops caused timeouts; plain answers are enough here
    req = urllib.request.Request(OLLAMA, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(json.load(r)["message"]["content"])


def decide(model, rules_text, posting):
    if not location_ok(posting["location"]):
        return {"decision": "discard", "rule": "location (code)",
                "reason": f"No location in GTA/Ontario or remote Canada: {posting['location']}"}
    return classify(model, rules_text, posting)


def evaluate(models):
    labels = {lab["id"]: lab for lab in yaml.safe_load(LABELS.read_text())["labels"]}
    rules_text = RULES.read_text()
    conn = tracker.connect()
    marks = ",".join("?" * len(labels))
    rows = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT id, title, company, location FROM postings WHERE id IN ({marks})", list(labels))}
    for model in models:
        print(f"\n=== {model}")
        correct = scored = false_discards = errors = 0
        t0 = time.time()
        for pid, lab in labels.items():
            try:
                res = decide(model, rules_text, rows[pid])
            except Exception as e:
                print(f"  {pid:>3} ERROR {e}")
                errors += 1
                continue
            if res["decision"] == "discard" and lab["label"] == "keep":
                false_discards += 1
            if lab["decidable_from"] == "job_description":
                mark, want = "-- ", "(needs JD)"
            else:
                want = lab["label"]
                ok = res["decision"] == want
                mark = "OK " if ok else "XX "
                scored += 1
                correct += ok
            print(f"  {pid:>3} {mark} got={res['decision']:<7} want={want:<10} | "
                  f"{rows[pid]['title'][:38]:<38} | {res['reason'][:60]}")
        print(f"  score {correct}/{scored} | false discards of keeps: {false_discards} | "
              f"errors: {errors} | {time.time() - t0:.0f}s")


def run(model=DEFAULT_MODEL):
    conn = tracker.connect()
    conn.executescript(TRIAGE_SCHEMA)
    rules_text = RULES.read_text()
    todo = conn.execute(
        """SELECT p.id, p.title, p.company, p.location FROM postings p
           LEFT JOIN triage_results t ON t.posting_id = p.id
           WHERE p.status = 'new' AND t.posting_id IS NULL ORDER BY p.id"""
    ).fetchall()
    kept = discarded = errors = 0
    t0 = time.time()
    for row in todo:
        try:
            res = decide(model, rules_text, dict(row))
        except Exception as e:  # left untriaged; the next run retries it
            print(f"  {row['id']:>3} ERROR {e}")
            errors += 1
            continue
        conn.execute("INSERT INTO triage_results VALUES (?, ?, ?, ?, ?, ?)",
                     (row["id"], model, res["decision"], res["rule"], res["reason"], tracker.now()))
        conn.commit()
        if res["decision"] == "discard":
            tracker.set_status(conn, row["id"], "triaged_out", note=f"{model}: {res['reason']}")
            discarded += 1
        else:
            kept += 1
        print(f"  {row['id']:>3} {res['decision']:<7} {row['company'][:18]:<18} | "
              f"{row['title'][:42]:<42} | {res['reason'][:55]}")
    print(f"Triage ({model}): {kept} kept, {discarded} discarded, {errors} errors, "
          f"{time.time() - t0:.0f}s")
    print("Tracker:", tracker.summary(conn))


def reset():
    """Undo all triage: discarded postings go back to 'new' and every triage result is removed."""
    conn = tracker.connect()
    conn.executescript(TRIAGE_SCHEMA)
    ids = [r[0] for r in conn.execute(
        "SELECT p.id FROM postings p JOIN triage_results t ON t.posting_id = p.id "
        "WHERE p.status = 'triaged_out'")]
    for pid in ids:
        tracker.set_status(conn, pid, "new", note="reset for triage v2")
    conn.execute("DELETE FROM triage_results")
    conn.commit()
    print(f"Reset {len(ids)} discards; all triage results cleared")
    print("Tracker:", tracker.summary(conn))


def restore(posting_id):
    conn = tracker.connect()
    conn.executescript(TRIAGE_SCHEMA)
    tracker.set_status(conn, posting_id, "new", note="restored by Sahil")
    # Record Sahil's decision so later runs never re-triage this posting.
    conn.execute("INSERT OR REPLACE INTO triage_results VALUES (?, ?, ?, ?, ?, ?)",
                 (posting_id, "sahil", "keep", "manual override", "Restored by Sahil", tracker.now()))
    conn.commit()
    print(f"Posting {posting_id} restored to 'new' and marked as kept by Sahil")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "eval" and len(sys.argv) > 2:
        evaluate(sys.argv[2:])
    elif cmd == "run":
        run(sys.argv[2] if len(sys.argv) > 2 else DEFAULT_MODEL)
    elif cmd == "reset":
        reset()
    elif cmd == "restore" and len(sys.argv) == 3:
        restore(int(sys.argv[2]))
    else:
        raise SystemExit("usage: triage.py eval MODEL... | run [MODEL] | reset | restore ID")
