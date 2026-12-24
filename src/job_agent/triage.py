"""Stage-1 triage with a local model via Ollama. Uses title, company and location only."""
import json
import sys
import time
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402

OLLAMA = "http://localhost:11434/api/chat"
RULES = tracker.CAREER_DATA / "triage" / "rules.yaml"
SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["keep", "discard"]},
        "rule": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["decision", "rule", "reason"],
}
SYSTEM = """You triage job postings for one candidate, using ONLY the rules below and ONLY the title, company and location given.
Do not guess what the job description says. If the information is not enough to apply a discard rule with confidence, decide "keep".
Put the exact rule you applied in "rule". Keep "reason" to one sentence.

RULES:
{rules}"""


DEFAULT_MODEL = "qwen3:14b"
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


def classify(model, rules_text, posting):
    user = (f"Title: {posting['title']}\nCompany: {posting['company']}\n"
            f"Location: {posting['location'] or 'unknown'}")
    body = {
        "model": model, "stream": False, "format": SCHEMA, "options": {"temperature": 0},
        "messages": [
            {"role": "system", "content": SYSTEM.format(rules=rules_text)},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(OLLAMA, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(json.load(r)["message"]["content"])


def evaluate(models, labels_file):
    labels = {lab["id"]: lab for lab in yaml.safe_load(Path(labels_file).read_text())["labels"]}
    rules_text = RULES.read_text()
    conn = tracker.connect()
    marks = ",".join("?" * len(labels))
    rows = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT id, title, company, location FROM postings WHERE id IN ({marks})", list(labels))}
    for model in models:
        print(f"\n=== {model}")
        correct = scored = false_discards = 0
        t0 = time.time()
        for pid, lab in labels.items():
            try:
                res = classify(model, rules_text, rows[pid])
            except Exception as e:  # report and continue; never hide a failure
                print(f"  {pid:>2} ERROR {e}")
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
            print(f"  {pid:>2} {mark} got={res['decision']:<7} want={want:<10} | "
                  f"{rows[pid]['title'][:38]:<38} | {res['reason'][:70]}")
        print(f"  score {correct}/{scored} | false discards of your keeps: {false_discards} | "
              f"{time.time() - t0:.0f}s")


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
    for row in todo:
        try:
            res = classify(model, rules_text, dict(row))
        except Exception as e:  # leave untriaged so the next run retries it
            print(f"  {row['id']:>3} ERROR {e}")
            errors += 1
            continue
        conn.execute(
            "INSERT INTO triage_results VALUES (?, ?, ?, ?, ?, ?)",
            (row["id"], model, res["decision"], res["rule"], res["reason"], tracker.now()),
        )
        conn.commit()
        if res["decision"] == "discard":
            tracker.set_status(conn, row["id"], "triaged_out",
                               note=f"{model}: {res['reason']}")
            discarded += 1
        else:
            kept += 1
        print(f"  {row['id']:>3} {res['decision']:<7} {row['company'][:22]:<22} | "
              f"{row['title'][:40]:<40} | {res['reason'][:60]}")
    print(f"Triage ({model}): {kept} kept, {discarded} discarded, {errors} errors")
    print("Tracker:", tracker.summary(conn))


def restore(posting_id):
    """Undo a discard: put the posting back to 'new' and drop its triage result."""
    conn = tracker.connect()
    conn.executescript(TRIAGE_SCHEMA)
    tracker.set_status(conn, posting_id, "new", note="restored by Sahil")
    conn.execute("DELETE FROM triage_results WHERE posting_id = ?", (posting_id,))
    conn.commit()
    print(f"Posting {posting_id} restored to 'new'")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "eval" and len(sys.argv) > 2:
        evaluate(sys.argv[2:], tracker.CAREER_DATA / "triage" / "labels_2026-12-23.yaml")
    elif cmd == "run":
        run(sys.argv[2] if len(sys.argv) > 2 else DEFAULT_MODEL)
    elif cmd == "restore" and len(sys.argv) == 3:
        restore(int(sys.argv[2]))
    else:
        raise SystemExit("usage: triage.py eval MODEL... | run [MODEL] | restore POSTING_ID")
