"""Read-only replay: run the OpenRouter BDS classifier on a sample and compare with the
current (Opus-era) verdicts. Writes nothing. Temporary — delete before merging."""
import csv, json, os, random, sys
import constituent_scan as c

bl = {d["symbol"]: d["company"] for d in json.load(open(c.BDS_BLACKLIST_FILE))}
rows = {r["Symbol"]: r for r in csv.DictReader(open(c.INDEX_CSV, newline=""))}
rng = random.Random(0)
targeted = rng.sample(sorted(bl), min(10, len(bl)))
clean = rng.sample(sorted(s for s, r in rows.items() if r["BDSStatus"] == "YES"), 10)
unknown = [s for s, r in rows.items() if r["BDSStatus"] == "UNKNOWN"][:5]

sample = {}
for s in targeted: sample[s] = (bl[s], "NO")
for s in clean + unknown: sample[s] = (rows[s]["Company"], rows[s]["BDSStatus"])

res, ok = c.check_bds_web_batch({s: n for s, (n, _) in sample.items()})
agree = 0
print(f"\n{'SYM':8}{'company':28}{'opus':9}{'new':9}")
for s, (n, old) in sample.items():
    new = res.get(s, "FAILED")
    agree += new == old
    print(f"{s:8}{n[:26]:28}{old:9}{new:9}{'' if new == old else '  <-- DIFF'}")
print(f"\ncompleted={ok} agreement {agree}/{len(sample)}")
