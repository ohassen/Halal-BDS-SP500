"""Print the full text of stored BDS batch answers for chosen symbols.

Reads results of an existing Message Batch (free to retrieve; Anthropic keeps batch
results for 29 days). Sends no new requests to the model and writes nothing to the repo.
Env: ANTHROPIC_API_KEY, BATCH_ID, SYMBOLS (comma-separated).
"""
import os

import anthropic

client = anthropic.Anthropic()
batch_id = os.environ["BATCH_ID"]
want = {s.strip() for s in os.environ["SYMBOLS"].split(",") if s.strip()}
found = set()
for r in client.messages.batches.results(batch_id):
    sym = r.custom_id[len("bds-"):]
    if sym not in want:
        continue
    found.add(sym)
    print("=" * 80)
    print(f"{sym}: result type {r.result.type}")
    if r.result.type != "succeeded":
        continue
    msg = r.result.message
    for block in msg.content:
        if block.type == "text":
            print(block.text)
        elif block.type == "server_tool_use":
            print(f"[search] {getattr(block, 'input', {})}")
        elif block.type == "web_search_tool_result":
            content = getattr(block, "content", None)
            if isinstance(content, list):
                for item in content:
                    print(f"  - {getattr(item, 'title', '')} {getattr(item, 'url', '')}")
print("=" * 80)
print("Not in this batch:", sorted(want - found) or "none")

# How many answers in the whole batch say the searches failed and the verdict rests on memory?
phrases = ("couldn't confirm", "could not confirm", "tool limit", "rests on my own knowledge",
           "from my own knowledge", "search call failed", "searches failed", "couldn't search",
           "could not search", "without searching")
total = memory = 0
mem_syms = []
for r in client.messages.batches.results(batch_id):
    if r.result.type != "succeeded":
        continue
    total += 1
    text = " ".join(b.text for b in r.result.message.content if b.type == "text").lower()
    if any(p in text for p in phrases):
        memory += 1
        verdict = "TARGETED" if "verdict: targeted" in text else ("NOT_TARGETED" if "not_targeted" in text else "UNKNOWN")
        mem_syms.append(f"{r.custom_id[4:]}={verdict}")
print(f"Answers that say search failed or rely on memory: {memory} of {total}")
print(", ".join(mem_syms))
