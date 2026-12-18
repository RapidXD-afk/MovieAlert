"""
Ask each ticket site which Delhi NCR cinemas it lists right now, and draft cinemas.json.

    python discover.py                     # print what each site returns + a draft
    python discover.py --write cinemas.json
    python discover.py --sources pvr,district

The draft takes the cinema list from the first source that has one (PVR INOX
first, as it lists theatres directly) and guesses 'match' keywords from each
name. It then checks which venues on the OTHER sites match, and lists the ones
that don't, so you can adjust the keywords. ALWAYS review the draft by hand.
"""
import argparse
import asyncio
import json
import logging
import os

from dotenv import load_dotenv

load_dotenv()

from catalog import Catalog  # noqa: E402
from models import AREAS, Cinema, norm  # noqa: E402
from providers import REGISTRY  # noqa: E402
from providers.pvr import area_of  # noqa: E402

STOP = {"pvr", "inox", "cinemas", "cinema", "cinepolis", "miraj", "carnival", "wave", "mall", "the",
        "pepsi", "gurugram", "gurgaon", "noida", "delhi", "ncr", "new", "sector", "sec", "city",
        "plaza", "square", "multiplex", "screens", "ghaziabad", "faridabad", "greater", "and", "of",
        "icon", "luxe", "gold", "imax", "dolby", "4dx", "ppl", "mx4d"}


def keywords(name: str, freq: dict[str, int], limit: int = 2) -> list[str]:
    """Guess 'match' keywords: prefer words that appear in only ONE cinema's name."""
    words = [w for w in norm(name).split() if w not in STOP and len(w) > 2 and not w.isdigit()]
    uniq = list(dict.fromkeys(words))
    ranked = sorted(uniq, key=lambda w: (freq.get(w, 1), -len(w)))  # rarest first, then longest
    picked = ranked[:limit]
    if not picked or min(freq.get(w, 1) for w in picked) > 1:
        # nothing unique to this cinema: use the whole name minus the chain brand (specific by construction)
        picked = [w for w in norm(name).split() if w not in ("pvr", "inox")]
    return picked


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", metavar="FILE", help="write the draft cinemas.json here")
    ap.add_argument("--sources", default=os.getenv("PROVIDERS", "pvr,bms,district"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)

    names = [n.strip() for n in args.sources.split(",") if n.strip()]
    if names == ["mock"]:
        from providers.mock import mock_providers
        providers = mock_providers()
    else:
        providers = [REGISTRY[n]() for n in names]

    venues: dict[str, dict[str, list[str]]] = {}
    for p in providers:
        print(f"\n=== {p.label} ===")
        try:
            venues[p.name] = await p.discover_venues()
        except Exception as e:  # noqa: BLE001
            print(f"  failed: {e!r}")
            continue
        for group, vs in venues[p.name].items():
            print(f"  [{group}] {len(vs)} venue(s)")
            for v in sorted(set(vs)):
                print(f"     {v}")

    base = next((n for n in ("pvr", "district", "bms") if venues.get(n)), None)
    if not base:
        raise SystemExit("\nNo source returned any venues, so there is nothing to draft.")

    all_names = sorted({n for vs in venues[base].values() for n in vs})
    freq: dict[str, int] = {}
    for n in all_names:
        for w in set(norm(n).split()):
            freq[w] = freq.get(w, 0) + 1
    drafts: dict[str, Cinema] = {}
    for group, vs in venues[base].items():
        for name in sorted(set(vs)):
            area = group if group in AREAS else (area_of(name) or "Delhi")
            cid = "-".join(norm(name).split())[:50]
            drafts.setdefault(cid, Cinema(cid, name, area, keywords(name, freq)))

    cat = Catalog([], list(drafts.values()))
    print(f"\n=== Draft: {len(drafts)} cinemas from {base} ===")
    for src, groups in venues.items():
        if src == base:
            continue
        vs = sorted({v for g in groups.values() for v in g})
        unmatched = [v for v in vs if cat.resolve(v, src) is None]
        print(f"  {src}: {len(vs) - len(unmatched)}/{len(vs)} venues match a drafted cinema")
        for v in unmatched[:25]:
            print(f"     no match: {v}")

    if args.write:
        data = [{"id": c.id, "name": c.name, "area": c.area, "match": c.match} for c in drafts.values()]
        with open(args.write, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"\nWrote {args.write}. Review it: fix 'area', tighten/loosen 'match', delete cinemas "
              "you don't want, and add 'match_by_source' where a site spells a name very differently.")
    else:
        print("\nRun again with --write cinemas.json to save this draft.")


if __name__ == "__main__":
    asyncio.run(main())
