"""Low-cost BDS screen: cheap web search -> Jev verdict -> DeepSeek second look.

Replaces the Claude Opus batch screen as the default BDS classifier. Tested on Dec 22,
2026 against 100 names (branch jev-v2-bds-test): 1 of 49 targets missed, 7 of 51 wrongly
flagged, $2.00 per 100 names. The setup leans toward flagging, per the owner's preference
to err on wrongly blacklisting rather than missing a target.

Per company:
  1. Evidence: two OpenRouter calls to EVIDENCE_MODEL with the Exa web search plugin,
     one on Israel R&D / acquisitions, one on BDS campaigns / settlements / military ties.
  2. Verdict: Jev (OpenRouter System One endpoint) answers one yes/no question per BDS
     criterion from that evidence only. TARGETED if any answer >= JEV_FLAG_AT.
  3. Second look: a top Jev score in [SECOND_LOOK_LOW, JEV_FLAG_AT) goes to DEEP_MODEL with
     its own Exa search; a TARGETED verdict there flags the company.
A company whose calls fail is retried once at the end of the same run; if it still fails,
it gets no new verdict and keeps its previous one (brand-new names are retried by the
next daily run). The spend cap (BDS_MAX_USD) covers the whole scan run, across every
call to screen_companies; names it leaves unscreened also keep their previous verdict,
so a stuck price or a failing name can never make the scan re-spend day after day.

Everything runs on one OPENROUTER_API_KEY (Exa and Jev are billed through OpenRouter).
"""
import os
import re
import time

import requests

API = "https://openrouter.ai/api/v1"
EVIDENCE_MODEL = os.environ.get("BDS_EVIDENCE_MODEL", "google/gemini-3.5-flash-lite")
JEV_MODEL = os.environ.get("BDS_JEV_MODEL", "jev-latest")
DEEP_MODEL = os.environ.get("BDS_DEEP_MODEL", "deepseek/deepseek-v4-pro-0813")
JEV_FLAG_AT = float(os.environ.get("BDS_JEV_FLAG_AT", "0.3"))
SECOND_LOOK_LOW = float(os.environ.get("BDS_SECOND_LOOK_LOW", "0.05"))
# Hard stop on OpenRouter spend per scan run (all phases together). A full quarter is
# ~355 names at ~$0.02 each.
MAX_USD = float(os.environ.get("BDS_MAX_USD", "15"))
_run_spent = 0.0  # spend so far in this process, shared by every screen_companies call
MAX_EVIDENCE_CHARS = 24000  # Jev's context is 64K tokens and noisy input hurts it

JEV_QUESTIONS = {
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

_DEEP_VERDICT_RE = re.compile(r"VERDICT:\s*(TARGETED|NOT_TARGETED|UNKNOWN)")
# Stored BDS codes: YES = not targeted (eligible), NO = targeted (blacklisted).
_TO_BDS = {"TARGETED": "NO", "NOT_TARGETED": "YES"}


class BudgetExceeded(Exception):
    pass


class _Client:
    def __init__(self, api_key: str, max_usd: float = MAX_USD, spent: float = 0.0):
        self.api_key = api_key
        self.max_usd = max_usd
        self.spent = spent

    def post(self, path: str, body: dict, timeout: int = 180) -> dict:
        if self.spent >= self.max_usd:
            raise BudgetExceeded(f"BDS screen spend reached ${self.spent:.2f}")
        for attempt in range(3):
            r = requests.post(f"{API}{path}", json=body, timeout=timeout,
                              headers={"Authorization": f"Bearer {self.api_key}"})
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            r.raise_for_status()
            data = r.json()
            cost = (data.get("usage") or {}).get("cost")
            if isinstance(cost, (int, float)):
                self.spent += cost
            return data
        raise RuntimeError("unreachable")

    def search_chat(self, model: str, prompt: str, max_results: int, max_tokens: int) -> dict:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "plugins": [{"id": "web", "engine": "exa", "max_results": max_results}],
            "max_tokens": max_tokens,
            "usage": {"include": True},
        }
        return self.post("/chat/completions", body)["choices"][0]["message"]


def gather_evidence(client: _Client, name: str, ticker: str) -> str:
    chunks = []
    for prompt in EVIDENCE_PROMPTS:
        msg = client.search_chat(EVIDENCE_MODEL, prompt.format(name=name, ticker=ticker), 6, 1500)
        parts = [msg.get("content") or ""]
        for a in msg.get("annotations") or []:
            c = a.get("url_citation") or {}
            if c.get("content"):
                parts.append(f"[{c.get('title', '')}] {c.get('url', '')}\n{c['content']}")
        chunks.append("\n\n".join(parts)[: MAX_EVIDENCE_CHARS // 2])
    return "\n\n---\n\n".join(chunks)


def jev_scores(client: _Client, name: str, ticker: str, evidence: str) -> dict[str, float]:
    body = {
        "model": JEV_MODEL,
        "state": {"company": f"{name} ({ticker})", "evidence": evidence},
        "questions": {k: {"type": "noul", "instructions": v} for k, v in JEV_QUESTIONS.items()},
    }
    answers = client.post("/systemone", body).get("answers") or {}
    missing = [k for k in JEV_QUESTIONS if "noul" not in (answers.get(k) or {})]
    if missing:
        raise ValueError(f"Jev returned no score for {missing}")
    return {k: float(answers[k]["noul"]) for k in JEV_QUESTIONS}


def deep_verdict(client: _Client, name: str, ticker: str) -> str:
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
    text = client.search_chat(DEEP_MODEL, prompt, 10, 4000).get("content") or ""
    found = _DEEP_VERDICT_RE.findall(text)
    return found[-1] if found else "UNKNOWN"


def decide(top_score: float, deep: str) -> str:
    """Final verdict from Jev's top score and the second look (if one ran)."""
    if top_score >= JEV_FLAG_AT or deep == "TARGETED":
        return "TARGETED"
    return "NOT_TARGETED"


def needs_second_look(top_score: float) -> bool:
    return SECOND_LOOK_LOW <= top_score < JEV_FLAG_AT


def _screen_one(client: "_Client", sym: str, name: str) -> tuple[str, dict]:
    evidence = gather_evidence(client, name, sym)
    scores = jev_scores(client, name, sym, evidence)
    top = max(scores.values())
    deep = deep_verdict(client, name, sym) if needs_second_look(top) else ""
    final = decide(top, deep)
    row = {"symbol": sym, "company": name, **{k: round(v, 3) for k, v in scores.items()},
           "jev_max": round(top, 3), "deep": deep, "final": final}
    return final, row


def screen_companies(targets: dict[str, str], api_key: str,
                     max_usd: float = MAX_USD) -> tuple[dict[str, str], list[dict], bool]:
    """Screen {symbol: company}. Returns (verdicts, audit_rows, completed).

    verdicts maps symbol -> "NO" (targeted) or "YES" (not targeted). A symbol that still
    fails after one retry, or that the spend cap left unscreened, is left out, so the
    caller keeps its previous verdict. completed is always True: re-running the whole
    screen the next day would re-spend on every name to retry a few.
    """
    global _run_spent
    client = _Client(api_key, max_usd, spent=_run_spent)
    verdicts: dict[str, str] = {}
    rows: list[dict] = []
    failed: list[str] = []
    stopped = False
    for attempt in (1, 2):
        todo = list(targets) if attempt == 1 else failed
        failed = []
        for sym in todo:
            name = targets[sym]
            try:
                final, row = _screen_one(client, sym, name)
            except BudgetExceeded as e:
                print(f"  WARNING: {e} (limit ${max_usd:.2f}); stopping the BDS screen. "
                      "Unscreened names keep their previous verdict.")
                stopped = True
                break
            except Exception as e:  # one bad name must not end the scan
                print(f"  BDS screen failed for {sym} (attempt {attempt}: "
                      f"{type(e).__name__}: {str(e)[:150]})")
                failed.append(sym)
                continue
            verdicts[sym] = _TO_BDS[final]
            rows.append(row)
            print(f"  {sym:6s} jev_max={row['jev_max']:.2f} second_look={row['deep'] or '-'} -> {final}")
        if stopped or not failed:
            break
    for sym in failed:
        rows.append({"symbol": sym, "company": targets[sym], "jev_max": "", "deep": "",
                     "final": "ERROR", **{k: "" for k in JEV_QUESTIONS}})
    _run_spent = client.spent
    targeted = sum(v == "NO" for v in verdicts.values())
    print(f"  BDS screen: {len(verdicts)} of {len(targets)} resolved, {targeted} targeted, "
          f"{len(failed)} failed twice; OpenRouter spend this run ${client.spent:.2f}")
    return verdicts, rows, True
