"""Nightly refresh for the Lottery Forecast Lab.

Adds any new Lucky Day Lotto and Powerball draws to lab/data/*.txt and writes the
current jackpots to lab/data/live.json, which the page reads when it loads.
Runs on GitHub Actions; Python standard library only.

Safety rules: it only ever ADDS draws newer than the last one on file, checks every
draw (right count of numbers, in range, no repeats), never rewrites history, and
keeps the previous jackpot figures if a site can't be read.
"""
import json, os, re, sys, urllib.request
from datetime import datetime, timedelta, timezone, date

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "lab", "data")
LDL_FILE, PB_FILE, LIVE_FILE = (os.path.join(DATA, f) for f in ("luckyday.txt", "powerball.txt", "live.json"))
UA = {"User-Agent": "Mozilla/5.0 (compatible; personal lottery lab refresh; GitHub Actions)"}
LOG = []
MON = ["Jan.", "Feb.", "March", "April", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MON3 = {m: i + 1 for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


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


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf-8", "replace")


def text(html):
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def dollars(s):
    s = s.replace(",", "").strip().lower()
    m = re.match(r"\$?\s*(\d+(?:\.\d+)?)\s*(billion|million|b|m)?", s)
    if not m:
        return None
    return float(m.group(1)) * {"billion": 1e9, "b": 1e9, "million": 1e6, "m": 1e6}.get(m.group(2) or "", 1)


def money(x):
    if x >= 1e9:
        return f"${x / 1e9:.2f} billion".replace(".00 ", " ")
    if x >= 1e6:
        s = f"{x / 1e6:.2f}".rstrip("0").rstrip(".")
        return f"${s} million"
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


def append_new(path, found, label, check):
    """Add draws newer than the last line on file. Returns how many were added."""
    have = read_draws(path)
    last = max(have, key=order)
    new = {}
    for key, nums in found.items():
        if key in have:
            if have[key] != nums:
                LOG.append(f"{label}: {key} on file as {have[key]} but source shows {nums}; kept the file")
            continue
        if order(key) <= order(last):
            continue       # never insert into the past
        if not check(nums):
            LOG.append(f"{label}: skipped {key} {nums} (failed checks)")
            continue
        new[key] = nums
    if new:
        body = open(path, encoding="utf-8").read()
        with open(path, "a", encoding="utf-8") as f:
            if body and not body.endswith("\n"):
                f.write("\n")
            for key in sorted(new, key=order):
                f.write(key + " " + " ".join(f"{n:02d}" for n in new[key]) + "\n")
    return len(new)


def order(key):     # 'YYMMDDm' midday before 'YYMMDDe' evening
    return key[:6] + {"m": "1", "e": "2"}.get(key[6:7], "")


def key_of(d, tag=""):
    return d.strftime("%y%m%d") + tag


DATE_RE = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})"


def lotteryusa_rows(url, count):
    """Result rows on a Lottery USA page: a weekday date followed by the drawn numbers."""
    t = text(get(url))
    rows = {}
    for m in re.finditer(DATE_RE + r"((?:\s+\d{1,2}){%d})" % count, t):
        mon = MON3.get(m.group(1))
        if not mon:
            continue
        d = date(int(m.group(3)), mon, int(m.group(2)))
        rows[d] = [int(x) for x in m.group(4).split()]
    return rows


# ---------- Lucky Day Lotto ----------
LDL_PAGES = {"m": "midday-lucky-day-lotto", "e": "lucky-day-lotto-evening"}


def lucky_day_draws():
    found = {}
    last = max(read_draws(LDL_FILE), key=order)
    last_day = datetime.strptime(last[:6], "%y%m%d").date()
    for tag, page in LDL_PAGES.items():
        base = f"https://www.lotteryusa.com/illinois/{page}/"
        try:
            rows = lotteryusa_rows(base, 5)
            # the game page shows about two weeks; reach for the year archive if we've fallen further behind
            if rows and min(rows) > last_day:
                rows.update(lotteryusa_rows(base + "year", 5))
            for d, nums in rows.items():
                found[key_of(d, tag)] = nums
            LOG.append(f"Lucky Day {'midday' if tag == 'm' else 'evening'} draws: lotteryusa.com ({len(rows)} rows read)")
        except Exception as e:  # noqa: BLE001
            LOG.append(f"Lucky Day {'midday' if tag == 'm' else 'evening'} draws: lotteryusa.com not readable ({type(e).__name__})")
    return found


# ---------- Powerball ----------
def powerball_draws():
    found = {}
    last = max(read_draws(PB_FILE), key=order)
    since = datetime.strptime(last[:6], "%y%m%d").strftime("%Y-%m-%d")
    try:   # New York State open data: the official winning numbers, usually posted the morning after
        url = ("https://data.ny.gov/resource/d6yy-54nr.json?$select=draw_date,winning_numbers"
               f"&$where=draw_date%3E%3D%27{since}%27&$order=draw_date&$limit=500")
        for r in json.loads(get(url)):
            d = datetime.strptime(r["draw_date"][:10], "%Y-%m-%d").date()
            found[key_of(d)] = [int(x) for x in r["winning_numbers"].split()]
        LOG.append(f"Powerball draws: data.ny.gov ({len(found)} rows since {since})")
    except Exception as e:  # noqa: BLE001
        LOG.append(f"Powerball draws: data.ny.gov not readable ({type(e).__name__})")
    try:   # Lottery USA fills in last night's draw before New York posts it
        rows = lotteryusa_rows("https://www.lotteryusa.com/powerball/", 6)
        for d, nums in rows.items():
            found.setdefault(key_of(d), nums)
        LOG.append(f"Powerball draws: lotteryusa.com ({len(rows)} rows read)")
    except Exception as e:  # noqa: BLE001
        LOG.append(f"Powerball draws: lotteryusa.com not readable ({type(e).__name__})")
    return found


# ---------- jackpots ----------
def next_weekday(now, weekdays, hour, minute):
    """Next draw on one of `weekdays` (0 = Monday) at hour:minute Central, today included if not yet drawn."""
    for i in range(8):
        d = (now + timedelta(days=i)).date()
        if d.weekday() in weekdays and (i > 0 or (now.hour, now.minute) < (hour, minute)):
            return d
    return now.date()


def ldl_jackpot(evening):
    try:
        t = text(get("https://www.illinoislottery.com/dbg/results/luckydaylotto"))
        m = re.search(r"JACKPOT IS CURRENTLY\s*(\$[\d,]+)", t, re.I)
        if m:
            LOG.append("Lucky Day jackpot: illinoislottery.com")
            return dollars(m.group(1))
    except Exception as e:  # noqa: BLE001  (the Illinois site often blocks cloud servers)
        LOG.append(f"illinoislottery.com not readable ({type(e).__name__})")
    pages = [LDL_PAGES["e"], LDL_PAGES["m"]] if evening else [LDL_PAGES["m"], LDL_PAGES["e"]]
    for p in pages:
        try:
            j = next_est(f"https://www.lotteryusa.com/illinois/{p}/")[0]
        except Exception as e:  # noqa: BLE001
            LOG.append(f"lotteryusa.com {p} not readable ({type(e).__name__})")
            continue
        if j:
            LOG.append(f"Lucky Day jackpot: lotteryusa.com ({p})")
            return j
    return None


def safe(label, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        LOG.append(f"{label}: not readable ({type(e).__name__})")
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
    LOG.append("Powerball jackpot: lotteryusa.com")
    return safe("Powerball jackpot", lambda: next_est("https://www.lotteryusa.com/powerball/"))


# ---------- main ----------
def tag_word(k):
    return {"m": "midday", "e": "evening"}.get(k[6:7], "")


def kdate(k):
    return datetime.strptime(k[:6], "%y%m%d").date()


def main():
    now = central_now()
    live = json.load(open(LIVE_FILE, encoding="utf-8")) if os.path.exists(LIVE_FILE) else {}

    n_ldl = append_new(LDL_FILE, lucky_day_draws(), "Lucky Day", lambda x: valid(x, 45, 5))
    n_pb = append_new(PB_FILE, powerball_draws(), "Powerball", lambda x: valid(x, 69, 5, 26))
    ldl, pb = read_draws(LDL_FILE), read_draws(PB_FILE)
    ldl_last, pb_last = max(ldl, key=order), max(pb, key=order)

    # the next Lucky Day draw follows the last one on file
    evening_next = ldl_last.endswith("m")
    next_ldl = kdate(ldl_last) + (timedelta(0) if evening_next else timedelta(days=1))
    next_ldl_tag = "evening" if evening_next else "midday"

    # ----- Lucky Day jackpot
    L = live.setdefault("ldl", {})
    j = ldl_jackpot(evening_next)
    if j and 50_000 <= j <= 20_000_000:
        prev = L.get("cash")
        if prev and j < prev - 100_000:        # it reset, so the last draw on file was won
            nums = " ".join(str(n) for n in ldl[ldl_last])
            L["last"] = {"when": nice(kdate(ldl_last), True),
                         "sub": f"{DAYS[kdate(ldl_last).weekday()]} {tag_word(ldl_last)} draw ({nums}); winner details not posted here"}
            L["sinceWon"] = nice(kdate(ldl_last))
        L["cash"] = j
        L["jackpot"] = money(j)
        since = L.get("sinceWon")
        L["jackpotSub"] = f"Advertised for the {nice(next_ldl)} {next_ldl_tag} draw" + (f"; last won {since}" if since else "")
    first = min(ldl, key=order)
    L["source"] = (f"Draw history: Illinois Lottery results, {len(ldl):,} drawings from {nice(kdate(first), True)} to the "
                   f"{nice(kdate(ldl_last), True)} {tag_word(ldl_last)} draw (the 1-to-45 format; formerly Little Lotto).")

    # ----- Powerball jackpot
    P = live.setdefault("pb", {})
    adv, cash = powerball_jackpot()
    if adv and cash and cash < adv:
        prev = P.get("adv")
        if prev and adv < prev * 0.6:          # reset: the last draw on file was won
            nums = " ".join(str(n) for n in pb[pb_last][:5])
            P["last"] = {"when": nice(kdate(pb_last), True),
                         "sub": f"{DAYS[kdate(pb_last).weekday()]}: jackpot won ({nums}, Powerball {pb[pb_last][5]}); winner details not posted here"}
        nd = next_weekday(now, (0, 2, 5), 21, 59)
        P.update(adv=adv, cash=cash, jackpot=money(adv),
                 jackpotSub=f"Estimate for {short_day(nd)} (cash {money(cash)})")
    first = min(pb, key=order)
    P["source"] = (f"Draw history: New York State open data and Lottery USA (Powerball winning numbers), {len(pb):,} drawings from "
                   f"{nice(kdate(first), True)}, when the current 69 and 26 ball format began, to {nice(kdate(pb_last), True)}.")

    # ----- Mega Millions and Illinois Lotto (for the best-value table)
    M = live.setdefault("mm", {})
    adv, cash = safe("Mega Millions jackpot", lambda: next_est("https://www.lotteryusa.com/mega-millions/"))
    if adv and cash and cash < adv:
        if M.get("advNum") and adv < M["advNum"] * 0.6:
            M["last"] = "Jackpot won in the last draw"
        M.update(adv=money(adv), advNum=adv, cash=cash, next=short_day(next_weekday(now, (1, 4), 22, 0)))
        LOG.append("Mega Millions jackpot: lotteryusa.com")
    T = live.setdefault("lotto", {})
    adv, _ = safe("Illinois Lotto jackpot", lambda: next_est("https://www.lotteryusa.com/illinois/lotto/"))
    if adv and adv >= 1_000_000:
        T.update(adv=money(adv), cash=round(adv * 0.45), next=short_day(next_weekday(now, (0, 3, 5), 21, 22)))
        LOG.append("Illinois Lotto jackpot: lotteryusa.com")

    live["updated"] = now.isoformat(timespec="minutes")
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
