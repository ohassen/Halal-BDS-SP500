"""Dump every stored answer from one BDS Message Batch as JSON lines in the job log.

Reads results of an existing batch (free to retrieve; Anthropic keeps them 29 days).
Sends no new model requests and writes nothing to the repo.
Env: ANTHROPIC_API_KEY, BATCH_ID.
"""
import json
import os

import anthropic

client = anthropic.Anthropic()
batch_id = os.environ["BATCH_ID"]
PHRASES = ("couldn't confirm", "could not confirm", "tool limit", "rests on my own knowledge",
           "from my own knowledge", "search call failed", "searches failed", "couldn't search",
           "could not search", "without searching")
print("BEGIN_BDS_DUMP")
for r in client.messages.batches.results(batch_id):
    row = {"symbol": r.custom_id[len("bds-"):], "result": r.result.type}
    if r.result.type == "succeeded":
        msg = r.result.message
        text = "\n".join(b.text for b in msg.content if b.type == "text")
        queries, urls = [], []
        for b in msg.content:
            if b.type == "server_tool_use":
                q = (getattr(b, "input", None) or {}).get("query")
                if q:
                    queries.append(q)
            elif b.type == "web_search_tool_result" and isinstance(getattr(b, "content", None), list):
                urls += [getattr(i, "url", "") for i in b.content]
        low = text.lower()
        row.update({
            "verdict": next((v for v in ("NOT_TARGETED", "TARGETED", "UNKNOWN") if f"verdict: {v.lower()}" in low), "UNPARSED"),
            "memory_based": any(p in low for p in PHRASES),
            "queries": queries,
            "result_urls": urls[:40],
            "text": text,
        })
    print("BDSROW " + json.dumps(row))
print("END_BDS_DUMP")
