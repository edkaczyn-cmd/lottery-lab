"""Nightly refresh for the Lottery Forecast Lab.

Adds any new Lucky Day Lotto and Powerball draws to lab/data/*.txt and writes the
current jackpots to lab/data/live.json, which the page reads when it loads.
Runs on GitHub Actions; Python standard library only.

Safety rules:
- Draws: only ever ADDS draws newer than the last one on file, in order, with no gaps
  (it stops at the first missing draw and waits for it). Every draw is checked (count,
  range, no repeats), and the sites are compared; if they disagree, that draw waits.
- Jackpots: keeps the previous figures if a site can't be read. A jackpot win is pinned
  to the draw where the jackpot reset (from Lottery USA's per-draw jackpots), or else to
  the scheduled draw(s) since the last good read.
"""
import html as htmlmod, json, os, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone, date

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "lab", "data")
LDL_FILE, PB_FILE, LIVE_FILE = (os.path.join(DATA, f) for f in ("luckyday.txt", "powerball.txt", "live.json"))
UA = {"User-Agent": "Mozilla/5.0 (compatible; personal lottery lab refresh; GitHub Actions)"}
LOG = []
MON = ["Jan.", "Feb.", "March", "April", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MON3 = {m: i + 1 for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}

# Draw schedules, US Central: (weekdays, hour, minute, tag). 0 = Monday.
LDL_SCHED = [(range(7), 12, 40, "m"), (range(7), 21, 22, "e")]
PB_SCHED = [((0, 2, 5), 21, 59, "")]
MM_SCHED = [((1, 4), 22, 0, "")]
LOTTO_SCHED = [((0, 3, 5), 21, 22, "")]


# ---------- small helpers ----------
def central_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago"))
    except Exception:  # noqa: BLE001  (no tz database: apply the US daylight-saving rule by hand)
        utc = datetime.now(timezone.utc)
        y = utc.year
        start = datetime(y, 3, 8 + (6 - datetime(y, 3, 8).weekday()) % 7, 8, tzinfo=timezone.utc)
        end = datetime(y, 11, 1 + (6 - datetime(y, 11, 1).weekday()) % 7, 7, tzinfo=timezone.utc)
        return utc.astimezone(timezone(timedelta(hours=-5 if start <= utc < end else -6)))


def get(url, tries=2):
    """One retry, after a pause, for rate limits, server errors and timeouts; a 403 or 404 is final."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or i + 1 == tries:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i + 1 == tries:
                raise
        time.sleep(10)


def err(e):
    return f"{type(e).__name__} {getattr(e, 'code', '')}".strip()


def text(page):
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page).replace("<!-- -->", "")
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", page)))


def dollars(s):
    s = s.replace(",", "").strip().lower()
    m = re.match(r"\$?\s*(\d+(?:\.\d+)?)\s*(billion|million|b|m)?", s)
    if not m:
        return None
    return float(m.group(1)) * {"billion": 1e9, "b": 1e9, "million": 1e6, "m": 1e6}.get(m.group(2) or "", 1)


def money(x):
    if x >= 1e9:
        return f"${x / 1e9:.2f}".rstrip("0").rstrip(".") + " billion"
    if x >= 1e6:
        return f"${x / 1e6:.2f}".rstrip("0").rstrip(".") + " million"
    return f"${x:,.0f}"


def nice(d, year=False):
    return f"{MON[d.month - 1]} {d.day}" + (f", {d.year}" if year else "")


def short_day(d):
    return f"{DAYS[d.weekday()][:3]}, {nice(d)}"


AMT = r"(\$[\d.,]+(?:\s*(?:Million|Billion))?)"


def next_est(url):
    """Lottery USA game pages: 'Next est. jackpot $X  Cash value: $Y'."""
    t = text(get(url))
    j = re.search(r"Next est\.? jackpot:?\s*" + AMT, t, re.I)
    c = re.search(r"Cash value:?\s*" + AMT, t, re.I)
    return (dollars(j.group(1)) if j else None, dollars(c.group(1)) if c else None)


# ---------- schedules ----------
def slots_between(t0, t1, sched):
    """Scheduled draws (naive Central datetime, tag) after t0 and at or before t1."""
    out, d = [], t0.date()
    while d <= t1.date():
        for days, h, mi, tag in sched:
            s = datetime(d.year, d.month, d.day, h, mi)
            if d.weekday() in days and t0 < s <= t1:
                out.append((s, tag))
        d += timedelta(days=1)
    return sorted(out)


def last_slot(now, sched):
    s = slots_between(now - timedelta(days=8), now, sched)
    return s[-1] if s else None


def next_slot(now, sched):
    return slots_between(now, now + timedelta(days=8), sched)[0]


# ---------- draw files ----------
def read_draws(path):
    rows = {}
    for line in open(path, encoding="utf-8").read().split("\n"):
        p = line.split()
        if p:
            rows[p[0]] = [int(x) for x in p[1:]]
    return rows


def valid(nums, white_max, k, extra_max=None):
    whites = nums[:k]
    if len(nums) != k + (1 if extra_max else 0) or len(set(whites)) != k or not all(1 <= n <= white_max for n in whites):
        return False
    return extra_max is None or 1 <= nums[k] <= extra_max


def order(key):     # 'YYMMDDm' midday before 'YYMMDDe' evening
    return key[:6] + {"m": "1", "e": "2"}.get(key[6:7], "")


def key_of(d, tag=""):
    return d.strftime("%y%m%d") + tag


def kdate(k):
    return datetime.strptime(k[:6], "%y%m%d").date()


def following(key, sched):
    """Key of the scheduled draw right after this one."""
    d = kdate(key)
    hm = {"m": (12, 40), "e": (21, 22)}.get(key[6:7], (23, 59))
    s, tag = next_slot(datetime(d.year, d.month, d.day, *hm), sched)
    return key_of(s.date(), tag)


def merge(sources, label):
    """Combine draws from several sites: key -> (numbers, how many sites agree). Disagreements are held back."""
    combined, conflicts = {}, set()
    for _, rows in sources:
        for k, nums in rows.items():
            if k in combined and combined[k][0] != nums:
                conflicts.add(k)
            n = combined.get(k, (nums, 0))[1]
            combined[k] = (combined.get(k, (nums, 0))[0], n + 1)
    for k in sorted(conflicts):
        LOG.append(f"{label}: sources disagree on {k}; holding it until they match")
        del combined[k]
    return combined


def slot_time(key):
    d = kdate(key)
    hm = {"m": (12, 40), "e": (21, 22)}.get(key[6:7])
    return datetime(d.year, d.month, d.day, *hm) if hm else datetime(d.year, d.month, d.day, 22, 0)


def append_new(path, found, label, check, sched, now):
    """Add the draws that come next on file, in order; stop at the first one no source has yet."""
    have = read_draws(path)
    last = max(have, key=order)
    for key in sorted(k for k in found if k in have and found[k][0] != have[k]):
        LOG.append(f"{label}: {key} on file as {have[key]} but a source shows {found[key][0]}; kept the file")
    new, slot = [], following(last, sched)
    while slot in found and slot_time(slot) <= now:
        nums, agree = found[slot]
        if not check(nums):
            LOG.append(f"{label}: {slot} {nums} failed the checks; stopped there")
            break
        if agree < 2 and slot_time(slot) > now - timedelta(hours=6):
            LOG.append(f"{label}: {slot} seen on one site only so far; adding it once a second site agrees or the draw is 6 hours old")
            break
        new.append(slot)
        slot = following(slot, sched)
    due = last_slot(now - timedelta(minutes=30), sched)       # results take a little while to post
    if due and order(key_of(due[0].date(), due[1])) >= order(slot):
        later = [k for k in found if order(k) > order(slot)]
        LOG.append(f"{label}: waiting for the {slot} draw" + (f"; {len(later)} later draw(s) held until it arrives" if later else ""))
    if new:
        body = open(path, encoding="utf-8").read()
        with open(path, "a", encoding="utf-8") as f:
            if body and not body.endswith("\n"):
                f.write("\n")
            for key in new:
                f.write(key + " " + " ".join(f"{n:02d}" for n in found[key][0]) + "\n")
    return len(new)


DATE_RE = (r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
           r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})")


def lotteryusa_rows(url, count):
    """Result rows on a Lottery USA page: a weekday date, the drawn numbers, then (sometimes) that draw's jackpot."""
    t = text(get(url))
    rows = {}
    for m in re.finditer(DATE_RE + r"((?:\s+\d{1,2}){%d})(?![\d,])(?:\s+Est\.? jackpot:?\s*%s)?" % (count, AMT), t):
        d = date(int(m.group(3)), MON3[m.group(1)], int(m.group(2)))
        rows[d] = ([int(x) for x in m.group(4).split()], dollars(m.group(5)) if m.group(5) else None)
    return rows


def lotterynet_days(url):
    """Lottery.net pages: blocks that each start with a weekday date."""
    t = text(get(url))
    marks = list(re.finditer(DATE_RE, t))
    for i, m in enumerate(marks):
        block = t[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(t)]
        yield date(int(m.group(3)), MON3[m.group(1)], int(m.group(2))), block


# ---------- Lucky Day Lotto ----------
LDL_PAGES = {"m": "midday-lucky-day-lotto", "e": "lucky-day-lotto-evening"}
NUM5 = r"((?:\d{1,2}\s+){4}\d{1,2})(?![\d,:])"


def lucky_day_draws(last_day):
    usa, net, jackpots = {}, {}, {}
    for tag, page in LDL_PAGES.items():
        base = f"https://www.lotteryusa.com/illinois/{page}/"
        word = "midday" if tag == "m" else "evening"
        try:
            rows = lotteryusa_rows(base, 5)
            if rows and min(rows) > last_day:      # fallen behind the ~2 weeks on the game page
                rows.update(lotteryusa_rows(base + "year", 5))
            for d, (nums, jp) in rows.items():
                usa[key_of(d, tag)] = nums
                if jp:
                    jackpots[key_of(d, tag)] = jp
            LOG.append(f"Lucky Day {word} draws: lotteryusa.com ({len(rows)} rows)")
        except Exception as e:  # noqa: BLE001
            LOG.append(f"Lucky Day {word} draws: lotteryusa.com not readable ({err(e)})")
    urls = ["https://www.lottery.net/illinois/lucky-day-lotto-evening/numbers"]
    for url in urls:
        try:
            days = list(lotterynet_days(url))
            for d, block in days:
                for tag, word in (("m", "Midday"), ("e", "Evening")):
                    m = re.search(word + r"\s+(?:\d{1,2}:\d{2}\s*[AP]M\s+)?" + NUM5, block)
                    if m:
                        net[key_of(d, tag)] = [int(x) for x in m.group(1).split()]
            LOG.append(f"Lucky Day draws: lottery.net ({len(days)} days)")
            if days and len(urls) == 1 and min(d for d, _ in days) > last_day:
                urls.append(f"{urls[0]}/{last_day.year}")
        except Exception as e:  # noqa: BLE001
            LOG.append(f"Lucky Day draws: lottery.net not readable ({err(e)})")
    return merge([("lotteryusa", usa), ("lottery.net", net)], "Lucky Day"), jackpots


# ---------- Powerball ----------
def powerball_draws(last_day):
    ny, usa, net = {}, {}, {}
    since = last_day.strftime("%Y-%m-%d")
    try:   # New York State open data: the official winning numbers, usually posted the morning after
        url = ("https://data.ny.gov/resource/d6yy-54nr.json?$select=draw_date,winning_numbers"
               f"&$where=draw_date%3E%3D%27{since}%27&$order=draw_date&$limit=500")
        for r in json.loads(get(url)):
            d = datetime.strptime(r["draw_date"][:10], "%Y-%m-%d").date()
            ny[key_of(d)] = [int(x) for x in r["winning_numbers"].split()]
        LOG.append(f"Powerball draws: data.ny.gov ({len(ny)} since {since})")
    except Exception as e:  # noqa: BLE001
        LOG.append(f"Powerball draws: data.ny.gov not readable ({err(e)})")
    try:
        for d, (nums, _) in lotteryusa_rows("https://www.lotteryusa.com/powerball/", 6).items():
            usa[key_of(d)] = nums
        LOG.append(f"Powerball draws: lotteryusa.com ({len(usa)} rows)")
    except Exception as e:  # noqa: BLE001
        LOG.append(f"Powerball draws: lotteryusa.com not readable ({err(e)})")
    try:
        for d, block in lotterynet_days("https://www.lottery.net/powerball/numbers"):
            m = re.match(r"\D{0,40}?((?:\d{1,2}\s+){5}\d{1,2})(?![\d,:])", block)   # skips a "Draw Payouts" link
            if m:
                net[key_of(d)] = [int(x) for x in m.group(1).split()]
        LOG.append(f"Powerball draws: lottery.net ({len(net)} rows)")
    except Exception as e:  # noqa: BLE001
        LOG.append(f"Powerball draws: lottery.net not readable ({err(e)})")
    return merge([("data.ny.gov", ny), ("lotteryusa", usa), ("lottery.net", net)], "Powerball")


# ---------- jackpots ----------
def ldl_jackpot(evening):
    """Returns (jackpot, exact): exact is False when only the other draw's page answered."""
    try:
        t = text(get("https://www.illinoislottery.com/dbg/results/luckydaylotto"))
        m = re.search(r"JACKPOT IS CURRENTLY\s*(\$[\d,]+)", t, re.I)
        if m:
            LOG.append("Lucky Day jackpot: illinoislottery.com")
            return dollars(m.group(1)), True
    except Exception as e:  # noqa: BLE001  (the Illinois site often blocks cloud servers)
        LOG.append(f"illinoislottery.com not readable ({err(e)})")
    pages = [LDL_PAGES["e"], LDL_PAGES["m"]] if evening else [LDL_PAGES["m"], LDL_PAGES["e"]]
    for i, p in enumerate(pages):
        try:
            j = next_est(f"https://www.lotteryusa.com/illinois/{p}/")[0]
        except Exception as e:  # noqa: BLE001
            LOG.append(f"Lucky Day jackpot: lotteryusa.com {p} not readable ({err(e)})")
            continue
        if j:
            LOG.append(f"Lucky Day jackpot: lotteryusa.com ({p})")
            return j, i == 0
    return None, False


def safe(label, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        LOG.append(f"{label}: not readable ({err(e)})")
        return (None, None)


def powerball_jackpot():
    try:
        t = text(get("https://www.powerball.com/"))
        j = re.search(r"Estimated Jackpot\s*(\$[\d.,]+\s*(?:Million|Billion))", t, re.I)
        c = re.search(r"Cash Value\s*(\$[\d.,]+\s*(?:Million|Billion))", t, re.I)
        if j and c:
            LOG.append("Powerball jackpot: powerball.com")
            return dollars(j.group(1)), dollars(c.group(1))
    except Exception:  # noqa: BLE001
        pass
    r = safe("Powerball jackpot", lambda: next_est("https://www.lotteryusa.com/powerball/"))
    if r[0]:
        LOG.append("Powerball jackpot: lotteryusa.com")
    return r


# ---------- wins ----------
def tag_word(k):
    return {"m": "midday", "e": "evening"}.get(k[6:7], "")


def won_at(G, now, sched):
    """Which draw a jackpot reset belongs to: the scheduled draw(s) since the last good read."""
    prev = G.get("checkedAt")
    t0 = datetime.fromisoformat(prev) if prev else now - timedelta(days=8)
    slots = slots_between(t0, now, sched) or [last_slot(now, sched)]   # none: the source lagged, so the latest draw
    keys = [key_of(s.date(), tag) for s, tag in slots]
    return keys[-1], (keys if len(keys) > 1 else [])


def label(k):
    return nice(kdate(k)) + (" " + tag_word(k) if tag_word(k) else "")


def record_win(G, key, maybe, draws):
    old = G.get("last") or {}
    if old.get("when"):
        G["prior"] = f"Previous jackpot win: {old['when']}."
    G["last"] = {"key": key, "when": nice(kdate(key), True), "maybe": maybe, "auto": True}
    G["sinceWon"] = nice(kdate(key))
    fill_win(G, draws)


def fill_win(G, draws):
    """Write the 'last won' line for wins this script found, adding the numbers once that draw is on file."""
    L = G.get("last")
    if not L or not L.get("auto"):
        return              # a hand-written line (with winner details) stays as it is
    if L.get("maybe"):
        L["sub"] = f"Won in one of the draws from {label(L['maybe'][0])} to {label(L['maybe'][-1])}; winner details not posted here"
        return
    key, nums = L["key"], draws.get(L["key"])
    shown = (" (" + " ".join(map(str, nums[:5])) + (f", Powerball {nums[5]}" if len(nums) == 6 else "") + ")") if nums else ""
    L["sub"] = f"{DAYS[kdate(key).weekday()]}{' ' + tag_word(key) if tag_word(key) else ''} draw{shown}: jackpot won; winner details not posted here"


# ---------- main ----------
def main():
    now_aware = central_now()
    now = now_aware.replace(tzinfo=None)
    stamp = now.isoformat(timespec="minutes")
    live = json.load(open(LIVE_FILE, encoding="utf-8")) if os.path.exists(LIVE_FILE) else {}

    ldl_have, pb_have = read_draws(LDL_FILE), read_draws(PB_FILE)
    found_ldl, row_jp = lucky_day_draws(kdate(max(ldl_have, key=order)))
    n_ldl = append_new(LDL_FILE, found_ldl, "Lucky Day", lambda x: valid(x, 45, 5), LDL_SCHED, now)
    n_pb = append_new(PB_FILE, powerball_draws(kdate(max(pb_have, key=order))), "Powerball",
                      lambda x: valid(x, 69, 5, 26), PB_SCHED, now)
    ldl, pb = read_draws(LDL_FILE), read_draws(PB_FILE)
    ldl_last, pb_last = max(ldl, key=order), max(pb, key=order)

    # ----- Lucky Day jackpot
    L = live.setdefault("ldl", {})
    known = L.get("last", {}).get("key")
    # Lottery USA lists each draw's jackpot: a draw was won if the next draw's jackpot is lower
    seq = sorted(row_jp, key=order)
    resets = [a for a, b in zip(seq, seq[1:]) if b == following(a, LDL_SCHED) and row_jp[b] < row_jp[a] - 25_000]
    if resets and (not known or order(resets[-1]) > order(known)):
        record_win(L, resets[-1], [], ldl)
        known = resets[-1]
        LOG.append(f"Lucky Day jackpot won in the {known} draw (from per-draw jackpots)")
    nd, ntag = next_slot(now, LDL_SCHED)
    j, exact = ldl_jackpot(ntag == "e")
    if j and 50_000 <= j <= 20_000_000:
        prev = L.get("cash")
        if exact and prev and j < prev - 25_000:     # reset to the starting jackpot: someone won
            key, maybe = won_at(L, now, LDL_SCHED)
            if known not in (maybe or [key]) and (not known or order(key) > order(known)):
                record_win(L, key, maybe, ldl)
                LOG.append(f"Lucky Day jackpot reset; win placed at {key}" + (" (one of several draws)" if maybe else ""))
        L.update(cash=j, jackpot=money(j), checkedAt=stamp)
        since = L.get("sinceWon")
        L["jackpotSub"] = f"Advertised for the {nice(nd)} {'evening' if ntag == 'e' else 'midday'} draw" + (f"; last won {since}" if since else "")
    elif L.get("last", {}).get("auto") and L.get("jackpotSub"):     # a win found without a fresh jackpot read
        L["jackpotSub"] = re.sub(r"; last won .*$", "", L["jackpotSub"]) + f"; last won {L['sinceWon']}"
    fill_win(L, ldl)
    first = min(ldl, key=order)
    L["source"] = (f"Draw history: Illinois Lottery results, {len(ldl):,} drawings from {nice(kdate(first), True)} to the "
                   f"{nice(kdate(ldl_last), True)} {tag_word(ldl_last)} draw (the 1-to-45 format; formerly Little Lotto).")

    # ----- Powerball jackpot
    P = live.setdefault("pb", {})
    adv, cash = powerball_jackpot()
    if adv and cash and cash < adv:
        prev = P.get("adv")
        if prev and adv < prev * 0.6:
            key, maybe = won_at(P, now, PB_SCHED)
            if order(key) > order(P.get("last", {}).get("key", "")):
                record_win(P, key, maybe, pb)
                LOG.append(f"Powerball jackpot reset; win placed at {key}")
        P.update(adv=adv, cash=cash, jackpot=money(adv), checkedAt=stamp,
                 jackpotSub=f"Estimate for {short_day(next_slot(now, PB_SCHED)[0])} (cash {money(cash)})")
    fill_win(P, pb)
    first = min(pb, key=order)
    P["source"] = (f"Draw history: New York State open data, Lottery USA and Lottery.net (Powerball winning numbers), {len(pb):,} drawings from "
                   f"{nice(kdate(first), True)}, when the current 69 and 26 ball format began, to {nice(kdate(pb_last), True)}.")

    # ----- Mega Millions and Illinois Lotto (for the best-value table)
    M = live.setdefault("mm", {})
    adv, cash = safe("Mega Millions jackpot", lambda: next_est("https://www.lotteryusa.com/mega-millions/"))
    if adv and cash and cash < adv:
        if M.get("advNum") and adv < M["advNum"] * 0.6:
            key, _ = won_at(M, now, MM_SCHED)
            M["last"] = f"Mega Millions' jackpot was last won {nice(kdate(key))}."
        M.update(adv=money(adv), advNum=adv, cash=cash, checkedAt=stamp)
        LOG.append("Mega Millions jackpot: lotteryusa.com")
    M["next"] = short_day(next_slot(now, MM_SCHED)[0])
    T = live.setdefault("lotto", {})
    adv, _ = safe("Illinois Lotto jackpot", lambda: next_est("https://www.lotteryusa.com/illinois/lotto/"))
    if adv and adv >= 1_000_000:
        T.update(adv=money(adv), cash=round(adv * 0.45))
        LOG.append("Illinois Lotto jackpot: lotteryusa.com")
    T["next"] = short_day(next_slot(now, LOTTO_SCHED)[0])

    live["updated"] = now_aware.isoformat(timespec="minutes")
    live["asOf"] = nice(now.date(), True)
    live["log"] = LOG
    with open(LIVE_FILE, "w", encoding="utf-8") as f:
        json.dump(live, f, indent=1)
        f.write("\n")

    print(f"Added {n_ldl} Lucky Day and {n_pb} Powerball draws. Latest: Lucky Day {ldl_last}, Powerball {pb_last}.")
    print("\n".join("- " + x for x in LOG))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"### Lottery lab refresh, {now:%b %-d %-I:%M %p} CT\n\n"
                    f"- New draws: {n_ldl} Lucky Day, {n_pb} Powerball\n"
                    f"- Latest on file: Lucky Day {nice(kdate(ldl_last), True)} {tag_word(ldl_last)}, Powerball {nice(kdate(pb_last), True)}\n"
                    f"- Lucky Day jackpot: {L.get('jackpot', 'unknown')} · Powerball: {P.get('jackpot', 'unknown')}\n\n"
                    + "\n".join("- " + x for x in LOG) + "\n")


if __name__ == "__main__":
    sys.exit(main())
