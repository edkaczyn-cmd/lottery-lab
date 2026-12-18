"""Nightly scratch-off refresh for the Lottery Forecast Lab.

Reads Lottery Valley's public Illinois scratch-off pages (which republish the
Illinois Lottery's prize reports) and writes lab/data/scratch.json in the shape
the page expects:
  {g: game #, p: price, wk: weeks on sale, odds: overall odds (0 if not published),
   est: 1 if the odds came from an earlier run, n: name,
   v: prize amounts, t: prizes printed, u: prizes still unclaimed}

Games Lottery Valley doesn't list, or whose page can't be read or fails the checks,
keep their last good figures, with their own "as of" date. Standard library only.
"""
import html as htmlmod, json, math, os, re, sys, time, urllib.request
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "lab", "data", "scratch.json")
BASE = "https://www.lotteryvalley.com"
UA = {"User-Agent": "Mozilla/5.0 (compatible; personal lottery lab, nightly refresh; GitHub Actions)"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
SHORT = ["Jan.", "Feb.", "March", "April", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf-8", "replace")


def strip(s):
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = s.replace("<!-- -->", "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", htmlmod.unescape(s)).strip()


def amount(s):
    m = re.match(r"\$([\d.,]+)([KM]?)", s)
    v = float(m.group(1).replace(",", ""))
    return round(v * {"K": 1e3, "M": 1e6, "": 1}[m.group(2)])


def parse_game(page):
    """Returns (price, odds, launched, rows) from one game page; rows are (prize text, left, total)."""
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    text = strip(page)
    table = next((t for t in re.findall(r"(?is)<table\b.*?</table>", page) if re.search(r"remaining prizes by tier", strip(t), re.I)), "")
    rows = []
    for tr in re.findall(r"(?is)<tr\b.*?</tr>", table):
        m = re.match(r"(\$[\d.,]+[KM]?)(?: Top prize)? ([\d,]+) of ([\d,]+)", strip(tr))
        if m:
            rows.append((m.group(1), int(m.group(2).replace(",", "")), int(m.group(3).replace(",", ""))))
    pm = re.search(r"Avg\. return per \$(\d+) ticket|costs \$(\d+)", text)
    price = int(pm.group(1) or pm.group(2)) if pm else None
    om = re.search(r"Overall odds 1 in ([\d.]+)", text)
    lm = re.search(r"Launched (" + "|".join(MONTHS) + r") (\d{1,2}), (\d{4})", text)
    launched = date(int(lm.group(3)), MONTHS.index(lm.group(1)) + 1, int(lm.group(2))) if lm else None
    return price, float(om.group(1)) if om else 0.0, launched, rows


def name_of(page, slug):
    h1 = strip((re.search(r"(?is)<h1[^>]*>(.*?)</h1>", page) or [None, ""])[1])
    n = re.split(r" Illinois Scratch-Off| Scratch-Off| \(Illinois\)| \(#\d+\)", h1)[0].strip()
    n = n.replace("®", "").strip()
    return (n or slug.replace("-", " ")).upper()


def chicago_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago"))
    except Exception:  # noqa: BLE001
        import update_lab
        return update_lab.central_now()


def main():
    now = chicago_now()
    today = now.date()      # the runner's clock is UTC; the 11:43 pm run would otherwise be "tomorrow"
    old = {}
    if os.path.exists(OUT):
        old = {g["g"]: g for g in json.load(open(OUT, encoding="utf-8"))["games"]}
    log, games = [], {}

    index = get(BASE + "/illinois/scratch-offs")
    links = list(dict.fromkeys(re.findall(r"/illinois/scratch-offs/(\d{4})-([a-z0-9-]+)", index)))
    log.append(f"{len(links)} games listed on Lottery Valley")
    for g, slug in links:
        time.sleep(1)    # be polite: one page a second
        try:
            page = get(f"{BASE}/illinois/scratch-offs/{g}-{slug}")
            price, odds, launched, rows = parse_game(page)
        except Exception as e:  # noqa: BLE001
            log.append(f"{g}: not readable ({type(e).__name__}), kept last figures")
            continue
        prev = old.get(g)
        ok = (price and rows and all(0 <= left <= total and total > 0 for _, left, total in rows)
              and [amount(r[0]) for r in rows] == sorted((amount(r[0]) for r in rows), reverse=True))
        rows = rows[::-1]    # smallest prize first, like the rest of the file
        if ok and prev and len(prev["t"]) == len(rows):
            # same tiers as last time: unclaimed counts can only fall, printed counts don't change
            if any(t != pt for (_, _, t), pt in zip(rows, prev["t"])) or any(u > pu for (_, u, _), pu in zip(rows, prev["u"])):
                stale = (today - date.fromisoformat(prev.get("asOf", today.isoformat()))).days > 7
                if stale:      # a week of "failing" means the source corrected its figures: take them
                    log.append(f"{g}: figures changed in a way that shouldn't happen; accepted after a week of holding")
                else:
                    ok = False
        if not ok:
            log.append(f"{g}: page failed the checks, kept last figures")
            continue
        same_tiers = prev and [r[2] for r in rows] == prev["t"]
        wk = max(1, math.ceil((today - launched).days / 7)) if launched else (prev or {}).get("wk", 0)
        est = 0
        if odds <= 0 and prev and prev.get("odds"):
            odds, est = prev["odds"], 1          # keep odds an earlier run found
        games[g] = {"g": g, "p": price, "wk": wk, "odds": odds, "est": est,
                    "n": prev["n"] if prev else name_of(page, slug),
                    "v": prev["v"] if same_tiers else [amount(r[0]) for r in rows],
                    "t": [r[2] for r in rows], "u": [r[1] for r in rows],
                    "asOf": today.isoformat(), **({"launched": launched.isoformat()} if launched else {})}

    if len(games) < 0.6 * max(len(links), 1) or len(games) < 20:
        print(f"Only {len(games)} games read; leaving scratch.json unchanged.\n" + "\n".join(log))
        return 0
    listed = dict(links)
    for g, prev in old.items():      # games no longer listed, or not readable tonight
        if g in games:
            continue
        age = (today - date.fromisoformat(prev.get("asOf", today.isoformat()))).days
        if g not in listed and age > 14:
            log.append(f"{g} {prev['n']}: off Lottery Valley's list for over 2 weeks (likely ended), removed")
            continue
        if prev.get("launched"):
            prev["wk"] = max(1, math.ceil((today - date.fromisoformat(prev["launched"])).days / 7))
        games[g] = prev
        if g not in listed:
            log.append(f"{g}: not on Lottery Valley's list, kept figures from {prev.get('asOf', 'earlier')}")

    out = {"updated": now.isoformat(timespec="minutes"), "asOf": f"{SHORT[today.month - 1]} {today.day}, {today.year}",
           "source": "Lottery Valley (republishing Illinois Lottery prize reports)", "log": log,
           "games": sorted(games.values(), key=lambda x: (x["p"], x["wk"]))}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
        f.write("\n")
    fresh = sum(1 for x in games.values() if x.get("asOf") == today.isoformat())
    msg = f"Scratch-offs: {fresh} of {len(games)} games refreshed from Lottery Valley."
    print(msg + "\n" + "\n".join(log))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"\n### Scratch-offs\n\n- {msg}\n" + "".join(f"- {x}\n" for x in log))
    return 0


if __name__ == "__main__":
    sys.exit(main())
