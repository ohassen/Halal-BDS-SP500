"""One-off test of the mixed BDS screen: Gemini Flash-Lite screens every name with one
web search, and DeepSeek V4 Pro takes a deeper look only at names Flash-Lite flags or
is unsure about. Verdicts are compared with the last Claude Opus screen.

Read-only with respect to the live index: reads index/bds_blacklist.json (names the last
screens marked TARGETED) and index/constituents.csv (names that passed); writes only to
experiments/out/ (uploaded as a workflow artifact, never committed).

Env: OPENROUTER_API_KEY (required). Optional: SAMPLE_PER_CLASS (50), BUDGET_USD (3.00, hard
stop), SCREEN_MODEL, DEEP_MODEL, ESCALATE_BELOW (0.8).
"""
import csv
import json
import os
import random
import re
import sys
import time

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

API = "https://openrouter.ai/api/v1"
KEY = os.environ.get("OPENROUTER_API_KEY", "")
SAMPLE = int(os.environ.get("SAMPLE_PER_CLASS", "50"))
BUDGET = float(os.environ.get("BUDGET_USD", "3.00"))
SCREEN_MODEL = os.environ.get("SCREEN_MODEL", "google/gemini-3.5-flash-lite")
DEEP_MODEL = os.environ.get("DEEP_MODEL", "deepseek/deepseek-v4-pro-0813")
ESCALATE_BELOW = float(os.environ.get("ESCALATE_BELOW", "0.8"))
OUT = os.path.join(os.path.dirname(__file__), "out")

spent = 0.0

CRITERIA = (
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


def _chat(model, prompt, max_results, max_tokens):
    global spent
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "plugins": [{"id": "web", "engine": "exa", "max_results": max_results}],
        "max_tokens": max_tokens,
        "usage": {"include": True},
    }
    for attempt in range(3):
        r = requests.post(f"{API}/chat/completions", json=body, timeout=180,
                          headers={"Authorization": f"Bearer {KEY}"})
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            time.sleep(2 ** (attempt + 1))
            continue
        r.raise_for_status()
        data = r.json()
        cost = (data.get("usage") or {}).get("cost")
        if isinstance(cost, (int, float)):
            spent += cost
        return data["choices"][0]["message"].get("content") or ""
    raise RuntimeError("unreachable")


def _parse(text):
    v = re.findall(r"VERDICT:\s*(TARGETED|NOT_TARGETED|UNKNOWN)", text or "")
    c = re.findall(r"CONFIDENCE:\s*([01](?:\.\d+)?)", text or "")
    return (v[-1] if v else "UNKNOWN"), (float(c[-1]) if c else 0.0)


def screen(name, ticker):
    prompt = (
        f"You are screening {name} (ticker {ticker}) for BDS concerns about Israel's "
        f"occupation of Palestinian territories. Search the web first. {CRITERIA}\n\n"
        "Reply in under 120 words with the key evidence and its source, then end with "
        "exactly two lines:\nVERDICT: TARGETED or NOT_TARGETED or UNKNOWN\n"
        "CONFIDENCE: a number from 0 to 1"
    )
    return _parse(_chat(SCREEN_MODEL, prompt, max_results=6, max_tokens=800))


def deep(name, ticker):
    prompt = (
        f"You are a compliance analyst checking whether {name} (ticker {ticker}) should be "
        "treated as a BDS concern in relation to Israel's occupation of Palestinian "
        "territories and its military operations there. Use the search results, and look "
        "specifically for: Israeli R&D or engineering centers (including through acquired "
        "Israeli companies), named BDS campaigns, Israeli military or government contracts, "
        "settlement operations, and listing by the UN OHCHR database, Who Profits or AFSC "
        f"Investigate. {CRITERIA}\n\nGive your reasoning briefly, then end with exactly two "
        "lines:\nVERDICT: TARGETED or NOT_TARGETED or UNKNOWN\nCONFIDENCE: a number from 0 to 1"
    )
    return _parse(_chat(DEEP_MODEL, prompt, max_results=10, max_tokens=4000))


def load_sample():
    root = os.path.join(os.path.dirname(__file__), "..", "index")
    targeted = [(e["symbol"], e["company"]) for e in json.load(open(os.path.join(root, "bds_blacklist.json")))]
    passed = [(r["Symbol"], r["Company"]) for r in csv.DictReader(open(os.path.join(root, "constituents.csv")))
              if r["BDSStatus"] == "YES"]
    rng = random.Random(20261222)  # same seed as the Jev test, so the same 100 names
    return ([(s, n, "TARGETED") for s, n in rng.sample(targeted, min(SAMPLE, len(targeted)))]
            + [(s, n, "NOT_TARGETED") for s, n in rng.sample(passed, min(SAMPLE, len(passed)))])


def main():
    if not KEY:
        print("OPENROUTER_API_KEY is not set. Add it as a repository secret, then re-run. "
              "Nothing was called and nothing was spent.")
        sys.exit(1)
    os.makedirs(OUT, exist_ok=True)
    rows = []
    for i, (sym, name, expected) in enumerate(load_sample(), 1):
        if spent >= BUDGET:
            print(f"Budget of ${BUDGET:.2f} reached after {i - 1} names; stopping.")
            break
        err = ""
        s_v, s_c, d_v, d_c = "ERROR", 0.0, "", None
        try:
            s_v, s_c = screen(name, sym)
            escalate = s_v != "NOT_TARGETED" or s_c < ESCALATE_BELOW
            if escalate and spent < BUDGET:
                d_v, d_c = deep(name, sym)
        except Exception as e:  # keep going; one bad name shouldn't end the test
            err = str(e)[:200]
        final = d_v or s_v
        rows.append({"symbol": sym, "company": name, "opus_verdict": expected,
                     "screen_verdict": s_v, "screen_conf": s_c, "deep_verdict": d_v,
                     "deep_conf": d_c, "final": final, "error": err})
        print(f"{i:3d} {sym:6s} opus={expected:12s} screen={s_v}({s_c:.2f}) "
              f"deep={d_v or '-'} final={final} {err}")

    with open(os.path.join(OUT, "results.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    ok = [r for r in rows if r["final"] != "ERROR"]
    t = [r for r in ok if r["opus_verdict"] == "TARGETED"]
    n = [r for r in ok if r["opus_verdict"] == "NOT_TARGETED"]
    missed = [r for r in t if r["final"] == "NOT_TARGETED"]
    unknown_t = [r for r in t if r["final"] == "UNKNOWN"]
    flagged = [r for r in n if r["final"] == "TARGETED"]
    unknown_n = [r for r in n if r["final"] == "UNKNOWN"]
    escalated = sum(1 for r in ok if r["deep_verdict"])
    screen_missed = [r for r in t if r["screen_verdict"] == "NOT_TARGETED" and r["screen_conf"] >= ESCALATE_BELOW]
    lines = ["# Mixed BDS test (Flash-Lite screen, DeepSeek on flagged or unsure names)", "",
             f"Names scored: {len(ok)} of {len(rows)}. Screen: {SCREEN_MODEL}. Deep: {DEEP_MODEL}. "
             f"Escalated to deep check: {escalated}. Reported OpenRouter cost: ${spent:.2f}.", "",
             f"- Opus TARGETED: {len(t)}. Mixed said TARGETED {len(t) - len(missed) - len(unknown_t)}, "
             f"UNKNOWN {len(unknown_t)}, NOT_TARGETED (missed) {len(missed)}.",
             f"- Opus NOT_TARGETED: {len(n)}. Mixed said TARGETED (extra flag) {len(flagged)}, "
             f"UNKNOWN {len(unknown_n)}.",
             f"- Missed by the screen and never escalated: {len(screen_missed)}.",
             "", "Missed: " + (", ".join(r["symbol"] for r in missed) or "none"),
             "Extra flags: " + (", ".join(r["symbol"] for r in flagged) or "none")]
    summary = "\n".join(lines)
    open(os.path.join(OUT, "summary.md"), "w").write(summary)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(summary + "\n")


if __name__ == "__main__":
    main()
