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


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "eval":
        raise SystemExit("usage: triage.py eval MODEL [MODEL ...]")
    evaluate(sys.argv[2:], tracker.CAREER_DATA / "triage" / "labels_2026-12-23.yaml")
