"""One-off test: can a cheap search + Jev (TypeSafe's decision model) reproduce the
BDS verdicts from the last Claude Opus screen?

Read-only with respect to the live index: it reads index/bds_blacklist.json (names the
last screens marked TARGETED) and index/constituents.csv (names that passed), and writes
results only to experiments/out/ (uploaded as a workflow artifact, never committed).

Pipeline per company:
  1. Evidence: one OpenRouter call to a cheap model with the Exa web search tool,
     asking for a factual summary of Israel/BDS-relevant facts with sources.
  2. Verdict: OpenRouter's System One endpoint with Jev, one yes/no ("noul") question
     per BDS criterion, judged only from that evidence.

Env: OPENROUTER_API_KEY (required). Optional: SAMPLE_PER_CLASS (default 50),
BUDGET_USD (default 3.00, hard stop), EVIDENCE_MODEL, JEV_MODEL.
"""
import csv
import json
import os
import random
import sys
import time

import requests

API = "https://openrouter.ai/api/v1"
KEY = os.environ.get("OPENROUTER_API_KEY", "")
SAMPLE = int(os.environ.get("SAMPLE_PER_CLASS", "50"))
BUDGET = float(os.environ.get("BUDGET_USD", "3.00"))
EVIDENCE_MODEL = os.environ.get("EVIDENCE_MODEL", "google/gemini-2.5-flash-lite")
JEV_MODEL = os.environ.get("JEV_MODEL", "jev-latest")
OUT = os.path.join(os.path.dirname(__file__), "out")
MAX_EVIDENCE_CHARS = 24000  # Jev's context is 64K tokens and noisy input hurts it

CRITERIA = {
    "campaign_target": (
        "Based only on `evidence`, is `company` an explicit, current target of a named "
        "BDS boycott or divestment campaign?"
    ),
    "complicit": (
        "Based only on `evidence`, is there credible, documented evidence that `company` is "
        "materially complicit in the Israeli military, the occupation, or the settlement "
        "enterprise (for example supplying cloud, AI, chips, surveillance or weapons "
        "technology to the Israeli military, or operating in or servicing settlements, or "
        "being listed in the UN OHCHR settlements database or by Who Profits)?"
    ),
    "israel_rnd": (
        "Based only on `evidence`, does `company` operate a research and development, "
        "engineering, product-development or design center in Israel, including one run "
        "through an acquired Israeli company? A sales, marketing or distribution office "
        "alone does not count."
    ),
    "defense_shareholder": (
        "Based only on `evidence`, is `company` individually named as a significant, "
        "disclosed shareholder of an Israeli weapons maker or defense contractor such as "
        "Elbit Systems? Incidental holdings through a broad index fund do not count."
    ),
}

spent = 0.0


def _post(path, body, timeout=120):
    global spent
    for attempt in range(3):
        r = requests.post(f"{API}{path}", json=body, timeout=timeout,
                          headers={"Authorization": f"Bearer {KEY}"})
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            time.sleep(2 ** (attempt + 1))
            continue
        r.raise_for_status()
        data = r.json()
        cost = (data.get("usage") or {}).get("cost")
        if isinstance(cost, (int, float)):
            spent += cost
        return data
    raise RuntimeError("unreachable")


def gather_evidence(name, ticker):
    prompt = (
        f"Company: {name} (ticker {ticker}). Search the web and report, as plain factual "
        "bullet points with the source URL after each, everything relevant to: Israeli "
        "R&D, engineering or design centers (including through acquired Israeli companies); "
        "named BDS boycott or divestment campaigns against it; contracts or supply "
        "relationships with the Israeli military or government; operations in or services "
        "to Israeli settlements; listing in the UN OHCHR settlements database, Who Profits "
        "or AFSC Investigate; and named stakes in Israeli defense companies. If you find "
        "nothing for a topic, say so. Do not give a verdict."
    )
    body = {
        "model": EVIDENCE_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "plugins": [{"id": "web", "engine": "exa", "max_results": 6}],
        "max_tokens": 1500,
        "usage": {"include": True},
    }
    data = _post("/chat/completions", body)
    msg = data["choices"][0]["message"]
    parts = [msg.get("content") or ""]
    for a in msg.get("annotations") or []:
        c = a.get("url_citation") or {}
        if c.get("content"):
            parts.append(f"[{c.get('title', '')}] {c.get('url', '')}\n{c['content']}")
    return "\n\n".join(parts)[:MAX_EVIDENCE_CHARS]


def jev_verdict(name, ticker, evidence):
    body = {
        "model": JEV_MODEL,
        "state": {"company": f"{name} ({ticker})", "evidence": evidence},
        "questions": {k: {"type": "noul", "instructions": v} for k, v in CRITERIA.items()},
    }
    data = _post("/systemone", body)
    answers = data.get("answers") or {}
    return {k: float((answers.get(k) or {}).get("noul", 0.0)) for k in CRITERIA}, data.get("model")


def load_sample():
    root = os.path.join(os.path.dirname(__file__), "..", "index")
    targeted = [(e["symbol"], e["company"]) for e in json.load(open(os.path.join(root, "bds_blacklist.json")))]
    passed = [(r["Symbol"], r["Company"]) for r in csv.DictReader(open(os.path.join(root, "constituents.csv")))
              if r["BDSStatus"] == "YES"]
    rng = random.Random(20261222)
    return ([(s, n, "TARGETED") for s, n in rng.sample(targeted, min(SAMPLE, len(targeted)))]
            + [(s, n, "NOT_TARGETED") for s, n in rng.sample(passed, min(SAMPLE, len(passed)))])


def main():
    if not KEY:
        print("OPENROUTER_API_KEY is not set. Add it as a repository secret, then re-run. "
              "Nothing was called and nothing was spent.")
        sys.exit(1)
    os.makedirs(OUT, exist_ok=True)
    rows = []
    jev_model = None
    for i, (sym, name, expected) in enumerate(load_sample(), 1):
        if spent >= BUDGET:
            print(f"Budget of ${BUDGET:.2f} reached after {i - 1} names; stopping.")
            break
        try:
            ev = gather_evidence(name, sym)
            probs, jev_model = jev_verdict(name, sym, ev)
            err = ""
        except Exception as e:  # keep going; one bad name shouldn't end the test
            probs, ev, err = {k: None for k in CRITERIA}, "", str(e)[:200]
        top = max((p for p in probs.values() if p is not None), default=None)
        rows.append({"symbol": sym, "company": name, "opus_verdict": expected,
                     **probs, "max_prob": top, "evidence_chars": len(ev), "error": err})
        print(f"{i:3d} {sym:6s} opus={expected:12s} jev_max={top if top is None else round(top, 2)} {err}")

    with open(os.path.join(OUT, "results.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    ok = [r for r in rows if r["max_prob"] is not None]
    lines = [f"# Jev BDS test", "",
             f"Names scored: {len(ok)} of {len(rows)} (errors: {len(rows) - len(ok)}). "
             f"Evidence model: {EVIDENCE_MODEL}. Jev model: {jev_model}. "
             f"Reported OpenRouter cost: ${spent:.2f}.", "",
             "| Threshold | Agreement | Opus TARGETED that Jev missed | Opus NOT_TARGETED that Jev flagged |",
             "|---|---|---|---|"]
    for t in (0.3, 0.5, 0.7):
        miss = [r for r in ok if r["opus_verdict"] == "TARGETED" and r["max_prob"] < t]
        flag = [r for r in ok if r["opus_verdict"] == "NOT_TARGETED" and r["max_prob"] >= t]
        agree = len(ok) - len(miss) - len(flag)
        n_t = sum(r["opus_verdict"] == "TARGETED" for r in ok)
        n_n = len(ok) - n_t
        lines.append(f"| {t} | {agree}/{len(ok)} | {len(miss)}/{n_t} | {len(flag)}/{n_n} |")
    miss5 = [r for r in ok if r["opus_verdict"] == "TARGETED" and r["max_prob"] < 0.5]
    if miss5:
        lines += ["", "Missed at 0.5: " + ", ".join(f"{r['symbol']} ({r['max_prob']:.2f})" for r in miss5)]
    summary = "\n".join(lines)
    open(os.path.join(OUT, "summary.md"), "w").write(summary)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(summary + "\n")


if __name__ == "__main__":
    main()
