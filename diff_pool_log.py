#!/usr/bin/env python3
"""Diff the main's and bot's matchmaking join bodies from a Fiddler log.

Run the bot and the main at the same time so both JOIN blocks are captured,
then:

    python3 diff_pool_log.py /path/to/fngw_pool_compare.log

It labels the block carrying SubRegionPings as MAIN (the real client sends it,
the bot does not) and prints every attribute side by side with mismatches
flagged. Zero mismatches means the split is account-side (rank/MMR bucket),
not the join body.
"""

import json
import re
import sys

FIELD_RE = re.compile(r"^\s+(/\S+?) = (.*)$")


def parse(path):
    blocks, cur = [], None
    with open(path, "r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.rstrip("\n")
            if line.startswith("===="):
                if cur:
                    blocks.append(cur)
                cur = None
            elif line.startswith("JOIN"):
                rest = line[len("JOIN"):].strip()
                cur = {"tag": rest, "fields": {}, "raw": None}
            elif cur is not None:
                m = FIELD_RE.match(line)
                if m:
                    cur["fields"][m.group(1)] = m.group(2)
                elif "[raw body]" in line:
                    cur["raw"] = line.split("[raw body]", 1)[1].strip()
    if cur:
        blocks.append(cur)
    return blocks


def attributes_of(block):
    raw = block.get("raw")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("attributes"), dict):
                return data["attributes"]
        except Exception:
            pass
    attrs = {k: v for k, v in block["fields"].items() if k.startswith("/")}
    return attrs or None


def is_main(attrs):
    return any("SubRegionPings" in k for k in attrs)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    candidates = []
    for block in parse(sys.argv[1]):
        attrs = attributes_of(block)
        if attrs:
            candidates.append((block, attrs))
    if len(candidates) < 2:
        print(f"found {len(candidates)} join body/bodies, need 2")
        return 1

    mains = [c for c in candidates if is_main(c[1])]
    bots = [c for c in candidates if not is_main(c[1])]
    if not mains or not bots:
        mains, bots = candidates[:1], candidates[1:2]
    main_attrs = mains[0][1]
    bot_attrs = bots[-1][1]

    print(f"{'ATTRIBUTE':<58} {'MAIN':<24} BOT")
    print("-" * 110)
    mismatches = 0
    for key in sorted(set(main_attrs) | set(bot_attrs)):
        mv = main_attrs.get(key, "<missing>")
        bv = bot_attrs.get(key, "<missing>")
        same = mv == bv
        if isinstance(mv, list) and isinstance(bv, list):
            same = sorted(map(str, mv)) == sorted(map(str, bv))
        if not same:
            mismatches += 1
        flag = "" if same else "  <== DIFF"
        print(f"{key:<58} {str(mv):<24} {bv}{flag}")

    print("-" * 110)
    print(f"{mismatches} mismatched attribute(s).")
    if mismatches == 0:
        print("Join bodies identical -> separation is account-side "
              "(rank/MMR bucket), not attributes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
