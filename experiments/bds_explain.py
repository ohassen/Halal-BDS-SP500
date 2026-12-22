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
