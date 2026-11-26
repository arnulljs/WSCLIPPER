#!/usr/bin/env python3
"""Download a starter pack of funny sound effects from Freesound (CC0 only: free to use, no credit needed).

  python get_sfx.py YOUR_FREESOUND_API_KEY

Free key: make an account, then https://freesound.org/apiv2/apply (use the "Client secret/Api key" value).
Saves to .\\sfx\\<name>.mp3 in the current folder; existing files are kept, so re-running only fills gaps.
Drop your own .mp3/.wav files in .\\sfx too. The file name is what the AI sees: "vine-boom.mp3" -> vine-boom.
"""
import json, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

# file name -> search queries, tried in order until one returns a CC0 hit. Edit freely.
PACK = {
    "bass-boom": ["vine boom", "bass boom impact", "deep boom hit"],
    "record-scratch": ["record scratch"],
    "boing": ["cartoon boing", "boing spring"],
    "slide-whistle-down": ["slide whistle down", "slide whistle"],
    "rimshot": ["rimshot", "ba dum tss"],
    "crickets": ["crickets awkward silence", "crickets night"],
    "sad-trombone": ["sad trombone", "wah wah trombone fail"],
    "air-horn": ["air horn"],
    "whoosh": ["whoosh swoosh fast", "whoosh"],
    "pop": ["cartoon pop", "bubble pop"],
    "ding": ["ding bell", "notification ding"],
    "dog-bark": ["small dog bark"],
    "crowd-gasp": ["crowd gasp", "audience gasp"],
    "crowd-ooh": ["crowd ooh", "audience ooh"],
    "cartoon-run": ["cartoon running feet", "cartoon run away"],
    "drumroll": ["drum roll"],
    "clown-horn": ["clown horn honk", "bike horn honk"],
    "dramatic-sting": ["dramatic sting dun dun", "dramatic hit"],
    "cartoon-slip": ["cartoon slip fall", "slip whistle fall"],
    "glass-break": ["glass break short"],
}
API = "https://freesound.org/apiv2/search/text/?"
UA = {"User-Agent": "clipper-sfx/1.0"}


def search(query, key):
    params = urllib.parse.urlencode({
        "query": query, "token": key, "page_size": 5, "sort": "downloads_desc",
        "filter": 'license:"Creative Commons 0" duration:[0.2 TO 4]',
        "fields": "id,name,username,previews",
    })
    with urllib.request.urlopen(urllib.request.Request(API + params, headers=UA), timeout=30) as r:
        return json.load(r).get("results", [])


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    key, out = sys.argv[1], Path("sfx")
    out.mkdir(exist_ok=True)
    sources = []
    for name, queries in PACK.items():
        f = out / f"{name}.mp3"
        if f.exists():
            print(f"  have {name}")
            continue
        hit = None
        for q in queries:
            try:
                hit = next(iter(search(q, key)), None)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    sys.exit("Freesound says the API key is invalid (use the 'Client secret/Api key' value).")
                print(f"  {name}: search failed ({e.code})")
            if hit:
                break
        if not hit:
            print(f"  {name}: no CC0 match, skipped (add your own {name}.mp3 if you want it)")
            continue
        url = hit["previews"]["preview-hq-mp3"]
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            f.write_bytes(r.read())
        sources.append(f"{name}.mp3  <-  https://freesound.org/s/{hit['id']}/  ({hit['name']} by {hit['username']}, CC0)")
        print(f"  got  {name}  ({hit['name']})")
    if sources:
        with open(out / "_sources.txt", "a", encoding="utf-8") as fh:
            fh.write("\n".join(sources) + "\n")
    print(f"\n{len(list(out.glob('*.mp3')))} sounds in {out.resolve()}. Listen to them once and delete any you don't like.")


if __name__ == "__main__":
    main()
