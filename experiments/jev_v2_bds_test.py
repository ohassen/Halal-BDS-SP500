"""One-off test of the proposed March BDS setup, on the same 100 names as the first
Jev test (same seed, same committed index files on this branch).

Read-only with respect to the live index: writes only to experiments/out/ (uploaded as a
workflow artifact, never committed). Never touches the scan, the index or trading.

Pipeline per company:
  1. Evidence: two OpenRouter calls to Gemini 3.5 Flash-Lite with the Exa web search tool,
     one on Israel R&D / acquisitions, one on BDS campaigns / settlements / military ties.
  2. Verdict: Jev on OpenRouter's System One endpoint, one yes/no ("noul") question per
     BDS criterion, judged only from that evidence. Flag if any answer >= FLAG_AT (0.3).
  3. Second look: names whose top Jev score is in [SECOND_LOW, FLAG_AT) go to DeepSeek V4
     Pro with its own Exa search; a TARGETED verdict there flags the name.
  Flags are final (no re-check of flagged names).

Env: OPENROUTER_API_KEY (required). Optional: BUDGET_USD (default 2.50, hard stop),
EVIDENCE_MODEL, JEV_MODEL, DEEP_MODEL, FLAG_AT, SECOND_LOW.
"""
import csv
import json
import os
import random
import re
import sys
import time

import requests

API = "https://openrouter.ai/api/v1"
KEY = os.environ.get("OPENROUTER_API_KEY", "")
SAMPLE = 50
BUDGET = float(os.environ.get("BUDGET_USD", "2.50"))
EVIDENCE_MODEL = os.environ.get("EVIDENCE_MODEL", "google/gemini-3.5-flash-lite")
JEV_MODEL = os.environ.get("JEV_MODEL", "jev-latest")
DEEP_MODEL = os.environ.get("DEEP_MODEL", "deepseek/deepseek-v4-pro-0813")
FLAG_AT = float(os.environ.get("FLAG_AT", "0.3"))
SECOND_LOW = float(os.environ.get("SECOND_LOW", "0.05"))
OUT = os.path.join(os.path.dirname(__file__), "out")
MAX_EVIDENCE_CHARS = 24000  # Jev's context is 64K tokens and noisy input hurts it

# Names whose verdict the owner's hand checks settled on Dec 22 (for reporting only).
HAND_TARGETED = {"CGNX", "SPGI", "PAYX", "GLW", "TSLA", "AKAM", "EL", "HD", "AVY", "BR", "XYL"}
HAND_CLEARED = {"PVH", "WDC", "BWXT", "AMGN", "TEL", "FSLR", "NKE", "MCK", "ANET", "CARR",
                "PSX", "NEM", "MNST", "CL", "TPR", "ALB", "LLY"}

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


DEEP_CRITERIA = (
    "Treat the company as TARGETED if ANY of these holds: (1) it is an explicit, current "
    "target of a named BDS boycott or divestment campaign; (2) there is credible, documented "
    "evidence that it is materially complicit in the Israeli military, the occupation or the "
    "settlement enterprise (for example supplying cloud, AI, chips, surveillance or weapons "
    "technology to the Israeli military, operating in or servicing settlements, or appearing "
    "in the UN OHCHR settlements database or Who Profits); (3) it operates a research and "
    "development, engineering, product-development or design center in Israel, including "
    "one run through an acquired Israeli company (a sales, marketing or distribution office "
    "alone does not count); (4) it is individually named as a significant, disclosed "
    "shareholder of an Israeli weapons maker or defense contractor such as Elbit Systems "
    "(incidental holdings through a broad index fund do not count). Otherwise it is "
    "NOT_TARGETED, or UNKNOWN if genuinely indeterminate."
)


EVIDENCE_PROMPTS = (
    "Company: {name} (ticker {ticker}). Search the web and report, as plain factual bullet "
    "points with the source URL after each, everything about: research and development, "
    "engineering, product-development or design centers in Israel; Israeli companies it has "
    "acquired or agreed to acquire (with dates) and whether their Israeli teams remain; and "
    "Israeli offices and what they do. If you find nothing for a topic, say so. Do not give "
    "a verdict.",
    "Company: {name} (ticker {ticker}). Search the web and report, as plain factual bullet "
    "points with the source URL after each, everything about: named BDS boycott or "
    "divestment campaigns against it; contracts or supply relationships with the Israeli "
    "military, police or government; operations in or services to Israeli settlements; "
    "listing in the UN OHCHR settlements database, Who Profits or AFSC Investigate; "
    "partnerships with companies on those lists; and named stakes in Israeli defense "
    "companies. If you find nothing for a topic, say so. Do not give a verdict.",
)


def _search_summary(prompt, max_results, max_tokens, model):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "plugins": [{"id": "web", "engine": "exa", "max_results": max_results}],
        "max_tokens": max_tokens,
        "usage": {"include": True},
    }
    data = _post("/chat/completions", body, timeout=180)
    msg = data["choices"][0]["message"]
    return msg, msg.get("content") or ""


def gather_evidence(name, ticker):
    chunks = []
    for p in EVIDENCE_PROMPTS:
        msg, text = _search_summary(p.format(name=name, ticker=ticker), 6, 1500, EVIDENCE_MODEL)
        parts = [text]
        for a in msg.get("annotations") or []:
            c = a.get("url_citation") or {}
            if c.get("content"):
                parts.append(f"[{c.get('title', '')}] {c.get('url', '')}\n{c['content']}")
        chunks.append("\n\n".join(parts)[: MAX_EVIDENCE_CHARS // 2])
    return "\n\n---\n\n".join(chunks)


def jev_verdict(name, ticker, evidence):
    body = {
        "model": JEV_MODEL,
        "state": {"company": f"{name} ({ticker})", "evidence": evidence},
        "questions": {k: {"type": "noul", "instructions": v} for k, v in CRITERIA.items()},
    }
    data = _post("/systemone", body)
    answers = data.get("answers") or {}
    return {k: float((answers.get(k) or {}).get("noul", 0.0)) for k in CRITERIA}, data.get("model")


def deep_check(name, ticker):
    prompt = (
        f"You are a compliance analyst checking whether {name} (ticker {ticker}) should be "
        "treated as a BDS concern in relation to Israel's occupation of Palestinian "
        "territories and its military operations there. Use the search results, and look "
        "specifically for: Israeli R&D or engineering centers (including through acquired "
        "Israeli companies), named BDS campaigns, Israeli military or government contracts, "
        "settlement operations, and listing by the UN OHCHR database, Who Profits or AFSC "
        f"Investigate. {DEEP_CRITERIA}\n\nGive your reasoning briefly, then end with exactly "
        "two lines:\nVERDICT: TARGETED or NOT_TARGETED or UNKNOWN\nCONFIDENCE: a number from 0 to 1"
    )
    _, text = _search_summary(prompt, 10, 4000, DEEP_MODEL)
    v = re.findall(r"VERDICT:\s*(TARGETED|NOT_TARGETED|UNKNOWN)", text)
    return v[-1] if v else "UNKNOWN"


def load_sample():
    root = os.path.join(os.path.dirname(__file__), "..", "index")
    targeted = [(e["symbol"], e["company"]) for e in json.load(open(os.path.join(root, "bds_blacklist.json")))]
    passed = [(r["Symbol"], r["Company"]) for r in csv.DictReader(open(os.path.join(root, "constituents.csv")))
              if r["BDSStatus"] == "YES"]
    rng = random.Random(20261222)  # same seed and files as the first Jev test
    t = [(s, n, "TARGETED") for s, n in rng.sample(targeted, min(SAMPLE, len(targeted)))]
    p = [(s, n, "NOT_TARGETED") for s, n in rng.sample(passed, min(SAMPLE, len(passed)))]
    # Interleave so a budget stop cuts both groups evenly.
    out = []
    for a, b in zip(t, p):
        out += [a, b]
    return out


def main():
    if not KEY:
        print("OPENROUTER_API_KEY is not set. Nothing was called and nothing was spent.")
        sys.exit(1)
    os.makedirs(OUT, exist_ok=True)
    rows = []
    jev_model = None
    for i, (sym, name, expected) in enumerate(load_sample(), 1):
        if spent >= BUDGET:
            print(f"Budget of ${BUDGET:.2f} reached after {i - 1} names; stopping.")
            break
        err, deep = "", ""
        probs = {k: None for k in CRITERIA}
        try:
            ev = gather_evidence(name, sym)
            probs, jev_model = jev_verdict(name, sym, ev)
            top = max(probs.values())
            if SECOND_LOW <= top < FLAG_AT and spent < BUDGET:
                deep = deep_check(name, sym)
            final = "TARGETED" if (top >= FLAG_AT or deep == "TARGETED") else "NOT_TARGETED"
        except Exception as e:  # keep going; one bad name shouldn't end the test
            top, final, err = None, "ERROR", str(e)[:200]
        hand = "TARGETED" if sym in HAND_TARGETED else "NOT_TARGETED" if sym in HAND_CLEARED else ""
        rows.append({"symbol": sym, "company": name, "opus_verdict": expected, "hand_check": hand,
                     **probs, "jev_max": top, "deep_verdict": deep, "final": final, "error": err})
        print(f"{i:3d} {sym:6s} opus={expected:12s} hand={hand or '-':12s} "
              f"jev_max={'-' if top is None else round(top, 2)} deep={deep or '-'} final={final} {err}")

    with open(os.path.join(OUT, "results.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    ok = [r for r in rows if r["final"] != "ERROR"]
    def truth(r):
        return r["hand_check"] or r["opus_verdict"]
    t = [r for r in ok if truth(r) == "TARGETED"]
    n = [r for r in ok if truth(r) == "NOT_TARGETED"]
    missed = [r for r in t if r["final"] != "TARGETED"]
    flagged = [r for r in n if r["final"] == "TARGETED"]
    seconds = [r for r in ok if r["deep_verdict"]]
    lines = ["# Jev v2 BDS test (two searches, Jev at %.2f, DeepSeek second look %.2f-%.2f)"
             % (FLAG_AT, SECOND_LOW, FLAG_AT), "",
             f"Names scored: {len(ok)} of {len(rows)}. Evidence: {EVIDENCE_MODEL}. Jev: {jev_model}. "
             f"Second look: {DEEP_MODEL} on {len(seconds)} name(s), flagged "
             f"{sum(r['deep_verdict'] == 'TARGETED' for r in seconds)}. "
             f"Reported OpenRouter cost: ${spent:.2f}.", "",
             "Truth = Opus verdict, corrected by the Dec 22 hand checks where they exist.", "",
             f"- Targets: {len(t)}. Missed: {len(missed)}: "
             + (", ".join(f"{r['symbol']} ({r['jev_max']})" for r in missed) or "none"),
             f"- Not targeted: {len(n)}. Wrongly flagged: {len(flagged)}: "
             + (", ".join(r["symbol"] for r in flagged) or "none")]
    summary = "\n".join(lines)
    open(os.path.join(OUT, "summary.md"), "w").write(summary)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(summary + "\n")


if __name__ == "__main__":
    main()
