"""Free BDS source lists as a first filter, before any paid AI screen.

index/bds_source_lists.json holds company names copied from published lists (UN OHCHR
settlements database, BDS movement targets) plus an alias table mapping list names to
tickers. match_source_lists() returns {symbol: "source: list name"} for every symbol in the
universe that a list covers. A match means TARGETED; no match means "not cleared" — the
caller still sends that name to the AI screen.
"""
import json
import os
import re
import unicodedata
from difflib import SequenceMatcher

SOURCE_LISTS_FILE = "index/bds_source_lists.json"
FUZZY_THRESHOLD = 0.92  # high on purpose: a wrong match blacklists a company permanently

_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc",
    "llc", "sa", "ag", "nv", "bv", "holdings", "holding", "group", "the", "class", "a", "b",
}


def normalize(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(.*?\)", " ", s)          # drop parentheticals like "(Gadish Group)"
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    words = [w for w in s.split() if w not in _SUFFIXES]
    return " ".join(words)


def load_source_lists(path: str = SOURCE_LISTS_FILE) -> dict:
    if not os.path.exists(path):
        return {"sources": {}, "aliases": {}}
    with open(path) as f:
        return json.load(f)


def match_source_lists(universe: dict[str, str], data: dict | None = None) -> dict[str, str]:
    """universe: {symbol: company name or symbol}. Returns {symbol: reason}."""
    data = data if data is not None else load_source_lists()
    aliases = {k: v for k, v in (data.get("aliases") or {}).items() if not k.startswith("_")}
    by_norm = {}
    for sym, name in universe.items():
        if name and name != sym:
            by_norm.setdefault(normalize(name), []).append(sym)

    hits: dict[str, str] = {}
    for key, src in (data.get("sources") or {}).items():
        for listed in src.get("names", []):
            reason = f"{key}: {listed}"
            for sym in aliases.get(listed, []):
                if sym in universe:
                    hits.setdefault(sym, reason)
            n = normalize(listed)
            if not n:
                continue
            for sym in by_norm.get(n, []):
                hits.setdefault(sym, reason)
            for cand, syms in by_norm.items():
                if cand != n and SequenceMatcher(None, n, cand).ratio() >= FUZZY_THRESHOLD:
                    for sym in syms:
                        hits.setdefault(sym, reason)
    return hits
