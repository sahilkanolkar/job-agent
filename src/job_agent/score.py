"""Stage 2: Claude scores shortlisted roles against the verified fact bank; code verifies every citation."""
import json
import re
import sys
import time
from pathlib import Path

import anyio
import yaml
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from job_agent import tracker  # noqa: E402

FACT_BANK = tracker.CAREER_DATA / "facts" / "fact_bank.yaml"
MODEL = "sonnet"
CAP_PER_RUN = 10

SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "fit_score": {"type": "integer", "minimum": 0, "maximum": 100},
        "recommendation": {"type": "string", "enum": ["pursue", "maybe", "skip"]},
        "hard_disqualifiers": {"type": "array", "items": {"type": "object", "properties": {
            "requirement_quote": {"type": "string"}, "why": {"type": "string"}},
            "required": ["requirement_quote", "why"]}},
        "matches": {"type": "array", "items": {"type": "object", "properties": {
            "requirement_quote": {"type": "string"},
            "fact_ids": {"type": "array", "items": {"type": "string"}},
            "explanation": {"type": "string"}},
            "required": ["requirement_quote", "fact_ids", "explanation"]}},
        "gaps": {"type": "array", "items": {"type": "object", "properties": {
            "requirement_quote": {"type": "string"},
            "severity": {"type": "string", "enum": ["must_have", "nice_to_have"]},
            "note": {"type": "string"}},
            "required": ["requirement_quote", "severity", "note"]}},
        "summary": {"type": "string"},
    },
    "required": ["fit_score", "recommendation", "hard_disqualifiers", "matches", "gaps", "summary"],
}

SCORES_SQL = """
CREATE TABLE IF NOT EXISTS scores (
    posting_id     INTEGER PRIMARY KEY REFERENCES postings(id),
    model          TEXT NOT NULL,
    fit_score      INTEGER,
    recommendation TEXT,
    result_json    TEXT NOT NULL,
    verified       INTEGER NOT NULL,
    problems       TEXT,
    at             TEXT NOT NULL
);
"""

SYSTEM = """You assess how well ONE candidate fits ONE job, for the candidate's private use.
Hard rules:
1. Use ONLY the candidate facts listed below. Never infer, embellish or add experience that is not stated.
2. Every match must cite fact IDs exactly as listed (for example CSCO2-05). Do not write fact IDs inside explanations.
3. Every requirement_quote must be copied EXACTLY, word for word, from the job description: one contiguous passage of at most 30 words. No paraphrasing, no ellipses.
4. A requirement with no supporting fact is a GAP. List it honestly; never stretch a fact to cover it.
5. hard_disqualifiers are must-have requirements the facts clearly do not meet (for example a required domain, licence, language, or years in a specific field).
6. fit_score is 0-100. Weigh must-haves far above nice-to-haves. Any hard disqualifier caps the score at 40.
7. recommendation: "pursue" (strong fit, no disqualifiers), "maybe" (real fit with notable gaps), "skip" (poor fit or disqualified).
8. Do not use any number in an explanation unless it appears in the cited facts or the quoted requirement.
9. Follow the candidate notes (phrasing rules, forbidden claims).

CANDIDATE FACTS:
{facts}

CANDIDATE NOTES:
{notes}"""


def load_facts():
    fb = yaml.safe_load(FACT_BANK.read_text())
    facts, notes = {}, []

    def add(fid, text, item=None):
        if item is not None and item.get("status") != "verified":
            return
        facts[fid] = text
        for k in ("phrasing", "forbidden", "use", "scope", "how", "attribution", "naming"):
            if item and item.get(k):
                notes.append(f"{fid} {k}: {item[k]}")

    for it in fb.get("experience_summary", []) + fb.get("credentials", []) + fb.get("personal_projects", []):
        add(it["id"], it["fact"], it)
    for role in fb.get("roles", []):
        if role.get("status") != "verified":
            continue
        add(role["id"], f"{role['title']}, {role['employer_line']}, {role['dates']}")
        for k in ("client_naming", "outcome", "phrasing"):
            if role.get(k):
                notes.append(f"{role['id']} {k}: {role[k]}")
        for it in role.get("facts", []):
            add(it["id"], it["fact"], it)
        for proj in role.get("projects", []):
            if proj.get("status") != "verified":
                continue
            for i, f in enumerate(proj.get("facts", []), 1):
                add(f"{proj['id']}-{i}", f"[{proj['name']}] {f}")
            if proj.get("claims_forbidden"):
                notes.append(f"{proj['id']} forbidden claims: {proj['claims_forbidden']}")
    skills = fb.get("skills", {})
    for i, s in enumerate(skills.get("allowed", []), 1):
        add(f"SKILL-{i}", s)
    for s in skills.get("forbidden", []):
        notes.append(f"Forbidden skill claim: {s}")
    for r in fb.get("standing_rules", []):
        notes.append(f"Rule: {r}")
    return facts, notes


def _norm(s):
    s = (s or "").lower().translate(str.maketrans({
        "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": "-", "\u2022": " ", "\u00a0": " "}))
    return re.sub(r"\s+", " ", s).strip()


NUM = re.compile(r"\d+(?:[.,]\d+)?")
FACT_ID = re.compile(r"\b[A-Z][A-Z0-9]*-[A-Z0-9-]+\b")


def _numbers(text):
    return NUM.findall(FACT_ID.sub("", text or ""))


def verify(res, jd, facts):
    problems, njd = [], _norm(jd)

    def quote_ok(q, where):
        if not q or _norm(q) not in njd:
            problems.append(f"{where}: quote not found in job description: {q[:80]!r}")

    for i, m in enumerate(res["matches"], 1):
        quote_ok(m["requirement_quote"], f"match {i}")
        if not m["fact_ids"]:
            problems.append(f"match {i}: no fact cited")
        cited = ""
        for fid in m["fact_ids"]:
            if fid not in facts:
                problems.append(f"match {i}: unknown or unverified fact id {fid}")
            else:
                cited += " " + facts[fid]
        allowed = set(_numbers(cited + " " + m["requirement_quote"]))
        for n in _numbers(m["explanation"]):
            if n not in allowed:
                problems.append(f"match {i}: number {n} is not in the cited facts or quote")
    for i, g in enumerate(res["gaps"], 1):
        quote_ok(g["requirement_quote"], f"gap {i}")
    for i, d in enumerate(res["hard_disqualifiers"], 1):
        quote_ok(d["requirement_quote"], f"disqualifier {i}")
    all_cited = " ".join(facts[f] for m in res["matches"] for f in m["fact_ids"] if f in facts)
    allowed = set(_numbers(all_cited + " " + jd))
    for n in _numbers(res["summary"]):
        if n not in allowed:
            problems.append(f"summary: number {n} is not supported")
    if res["hard_disqualifiers"] and res["fit_score"] > 40:
        problems.append("score above 40 despite a hard disqualifier")
    return problems


async def ask_claude(system, user, feedback=None):
    prompt = user
    if feedback:
        prompt += ("\n\nYOUR PREVIOUS ANSWER FAILED VERIFICATION:\n" + feedback +
                   "\nFix every problem. Quote exactly; cite only listed fact IDs.")
    opts = ClaudeAgentOptions(
        model=MODEL, tools=[], setting_sources=[], permission_mode="dontAsk", max_turns=3,
        system_prompt=system, output_format={"type": "json_schema", "schema": SCORE_SCHEMA},
    )
    result = None
    async for msg in query(prompt=prompt, options=opts):
        if isinstance(msg, ResultMessage):
            if getattr(msg, "is_error", False):
                raise RuntimeError(f"Claude returned an error: {msg.result}")
            result = msg.structured_output
            if result is None and msg.result:
                text = msg.result.strip().removeprefix("```json").removesuffix("```").strip()
                result = json.loads(text)
    if result is None:
        raise RuntimeError("no structured output returned")
    return result


def run(ids=None, cap=CAP_PER_RUN):
    conn = tracker.connect()
    conn.executescript(SCORES_SQL)
    facts, notes = load_facts()
    system = SYSTEM.format(facts="\n".join(f"{k}: {v}" for k, v in facts.items()),
                           notes="\n".join(notes))
    rows = conn.execute(
        """SELECT p.id, p.title, p.company, p.location, d.text FROM postings p
           JOIN triage_results t ON t.posting_id = p.id AND t.decision = 'keep'
           LEFT JOIN job_descriptions d ON d.posting_id = p.id
           LEFT JOIN scores s ON s.posting_id = p.id
           WHERE p.status = 'new' AND s.posting_id IS NULL ORDER BY p.id"""
    ).fetchall()
    if ids:
        rows = [r for r in rows if r["id"] in ids]
    for r in rows:
        if not r["text"]:
            print(f"  {r['id']:>3} needs a job description first: {r['company']} | {r['title']}")
    rows = [r for r in rows if r["text"]][:cap]
    print(f"Scoring {len(rows)} role(s) with {MODEL} against {len(facts)} verified facts")
    for r in rows:
        user = f"JOB: {r['title']} at {r['company']} ({r['location']})\n\nJOB DESCRIPTION:\n{r['text']}"
        t0 = time.time()
        try:
            res = anyio.run(ask_claude, system, user)
            problems = verify(res, r["text"], facts)
            if problems:
                res = anyio.run(ask_claude, system, user, "\n".join(problems))
                problems = verify(res, r["text"], facts)
        except Exception as e:
            print(f"  {r['id']:>3} ERROR {e}  (if this mentions auth or login, run: claude auth status)")
            continue
        verified = int(not problems)
        conn.execute("INSERT OR REPLACE INTO scores VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (r["id"], MODEL, res["fit_score"], res["recommendation"], json.dumps(res),
                      verified, "\n".join(problems) or None, tracker.now()))
        conn.commit()
        tracker.set_status(conn, r["id"], "scored",
                           note=f"{res['recommendation']} {res['fit_score']} "
                                f"({'verified' if verified else 'UNVERIFIED'})")
        print(f"  {r['id']:>3} {res['fit_score']:>3} {res['recommendation']:<7} "
              f"{'verified  ' if verified else 'UNVERIFIED'} | {r['company'][:12]:<12} | "
              f"{r['title'][:42]:<42} | {time.time() - t0:.0f}s")
        if problems:
            print("        problems:", "; ".join(problems)[:300])


def show(pid):
    conn = tracker.connect()
    conn.executescript(SCORES_SQL)
    row = conn.execute("SELECT s.*, p.title, p.company FROM scores s JOIN postings p "
                       "ON p.id = s.posting_id WHERE s.posting_id = ?", (pid,)).fetchone()
    if not row:
        raise SystemExit(f"No score for posting {pid}")
    res, (facts, _) = json.loads(row["result_json"]), load_facts()
    print(f"#{pid} {row['company']} | {row['title']}")
    print(f"Score {row['fit_score']} | {row['recommendation']} | "
          f"{'verified' if row['verified'] else 'UNVERIFIED'}\n")
    print("SUMMARY:", res["summary"], "\n")
    if res["hard_disqualifiers"]:
        print("HARD DISQUALIFIERS:")
        for d in res["hard_disqualifiers"]:
            print(f'  - "{d["requirement_quote"]}"\n    {d["why"]}')
        print()
    print("MATCHES:")
    for m in res["matches"]:
        print(f'  - "{m["requirement_quote"]}"\n    {m["explanation"]}')
        for fid in m["fact_ids"]:
            print(f"      [{fid}] {facts.get(fid, '(unknown fact)')[:110]}")
    print("\nGAPS:")
    for g in res["gaps"]:
        print(f'  - ({g["severity"]}) "{g["requirement_quote"]}"\n    {g["note"]}')
    if row["problems"]:
        print("\nVERIFIER PROBLEMS:\n" + row["problems"])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "run":
        run(ids={int(a) for a in sys.argv[2:]} or None)
    elif cmd == "show" and len(sys.argv) == 3:
        show(int(sys.argv[2]))
    else:
        raise SystemExit("usage: score.py run [POSTING_ID ...] | show POSTING_ID")
