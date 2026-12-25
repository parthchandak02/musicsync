"""Numbers for the Stats page. Read-only queries, plain dicts out.

Rules every number follows:
- A song liked on both services counts once: likes are joined through `track_matches` (status ok).
- "Over time" uses only likes the person made themselves (never `by_sync`), by the date the service
  gives. YouTube Music gives none, so those likes are left out of anything with a date.
- A day with IMPORT_DAY or more likes is a library moved in from elsewhere, not taste on that day:
  it is left out of the history and reported on its own.
- Days, weeks and hours are in the app's time zone. Hours and weekdays use exact-time plays only."""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from . import config, db

IMPORT_DAY = 100    # likes on one day; nobody likes 100 songs by hand
HOURS_FROM = 7      # days with plays before the time of day says anything
WEEKDAYS_FROM = 28  # days of logging before weekdays do: four of each
DAYS_SHOWN = 28
RELEASE_YEARS = 20
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WEEKDAYS_LONG = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _day(ts: float) -> date:
    return datetime.fromtimestamp(ts, config.TZ).date()


def _json(text, empty):
    """Stored JSON as the kind of value `empty` is. Older rows were encoded more than once: a string
    inside is read again."""
    for _ in range(8):
        if not isinstance(text, str):
            break
        try:
            text = json.loads(text)
        except ValueError:
            break
    return text if isinstance(text, type(empty)) else empty


def _artist(name: str) -> str:
    return name.strip().removesuffix(" - Topic").strip()


def _credits(names) -> list[str]:
    return db.uniq(_artist(n) for n in names or [] if n)


def day_label(d: date, today: date | None = None) -> str:
    return d.strftime("%-d %b") if today is None or d.year == today.year else d.strftime("%-d %b %Y")


def hour_label(h: int) -> str:
    return f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}"


def length(ms: int | None) -> str:
    """Listening time in words: "5 h 3 min", "42 min", "214 h"."""
    mins = round((ms or 0) / 60000)
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h:,} h" if h >= 100 or not m else f"{h} h {m} min"


# --- liked songs, once each -----------------------------------------------------------------------
def songs(con) -> list[dict]:
    """Every song liked now, once across both services. `liked` is the first date the person liked it
    themselves, None when no service gives one (YouTube Music, or added by the sync)."""
    parent: dict[tuple, tuple] = {}

    def root(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in con.execute("SELECT spotify_id, ytm_id FROM track_matches "
                         "WHERE status='ok' AND spotify_id IS NOT NULL AND ytm_id IS NOT NULL"):
        parent[root(("ytm", r["ytm_id"]))] = root(("spotify", r["spotify_id"]))
    out: dict[tuple, dict] = {}
    # Spotify first: its credits, dates and pictures are the fuller ones, so they name the song
    for r in con.execute("""SELECT l.service, l.track_id, l.liked_at, l.by_sync, t.title, t.artists, t.duration_ms, t.extra
                            FROM likes l JOIN tracks t ON t.service=l.service AND t.service_id=l.track_id
                            WHERE l.removed_at IS NULL ORDER BY l.service, l.liked_at DESC"""):
        s = out.get(k := root((r["service"], r["track_id"])))
        if s is None:
            extra = _json(r["extra"], {})
            s = out[k] = {"title": r["title"], "artists": _credits(_json(r["artists"], [])), "duration_ms": r["duration_ms"],
                          "image": extra.get("image"), "released": extra.get("release_date"), "services": set(), "liked": None}
        s["services"].add(r["service"])
        if r["liked_at"] and not r["by_sync"]:
            s["liked"] = min(s["liked"] or r["liked_at"], r["liked_at"])
    return list(out.values())


def by_artist(rows: list[dict], limit: int, least: int = 1) -> list[dict]:
    """Artists by how many of these songs credit them; equal counts in name order."""
    n: Counter = Counter()
    name: dict[str, str] = {}
    image: dict[str, str] = {}
    for s in rows:
        for a in s["artists"]:
            k = a.casefold()
            n[k] += s.get("n", 1)
            name.setdefault(k, a)
            if s.get("image"):
                image.setdefault(k, s["image"])
    top = sorted((k for k in n if n[k] >= least), key=lambda k: (-n[k], k))[:limit]
    return [{"name": name[k], "n": n[k], "image": image.get(k)} for k in top]


def history(liked: list[dict]) -> dict:
    """Songs liked by hand per month, and each year's top artists."""
    dated = [(_day(s["liked"]), s) for s in liked if s["liked"]]
    per_day = Counter(d for d, _ in dated)
    imports = sorted((d, n) for d, n in per_day.items() if n >= IMPORT_DAY)
    moved = {d for d, _ in imports}
    kept = [(d, s) for d, s in dated if d not in moved]
    out = {"n": len(kept), "months": [], "years": [], "undated": len(liked) - len(dated),
           "imports": [{"day": day_label(d) + f" {d.year}", "n": n} for d, n in imports]}
    if not kept:
        return out
    first, last = min(min(d for d, _ in kept), min(moved, default=date.max)), datetime.now(config.TZ).date()
    out["since"] = min(d for d, _ in kept).strftime("%b %Y")
    per_month = Counter((d.year, d.month) for d, _ in kept)
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        out["months"].append({"year": y, "month": m, "n": per_month[(y, m)]})
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    years = defaultdict(list)
    for d, s in kept:
        years[d.year].append(s)
    for y in sorted(years, reverse=True):
        out["years"].append({"year": y, "n": len(years[y]), "so_far": y == last.year,
                             "artists": by_artist(years[y], 3, least=2)})   # one song is not a favourite
    return out


def releases(liked: list[dict], today: date | None = None) -> list[dict]:
    """Liked songs by the year their release came out (Spotify's album date): the last RELEASE_YEARS
    one by one, everything older together."""
    this = (today or datetime.now(config.TZ).date()).year
    n = Counter(int(s["released"][:4]) for s in liked if s["released"] and s["released"][:4].isdigit()
                and 1900 < int(s["released"][:4]) <= this + 1)
    if not n:
        return []
    start = this - RELEASE_YEARS + 1
    old = sum(v for y, v in n.items() if y < start)
    return [{"label": f"Before {start}", "n": old, "tick": "Older"}] + [
        {"label": str(y), "n": n[y], "tick": str(y) if y % 5 == 0 else ""} for y in range(start, max(this, max(n)) + 1)]


# --- the page's time range --------------------------------------------------------------------------
def window(liked: list[dict], rng: str, today: date | None = None) -> dict | None:
    """Likes in the chosen range, counted like `history` (made by hand, dated, no library moved in):
    the last 28 days one by one, or the last 6 months month by month. None for all time, where the
    page shows `history` itself."""
    if rng not in ("short_term", "medium_term"):
        return None
    today = today or datetime.now(config.TZ).date()
    dated = [(_day(s["liked"]), s) for s in liked if s["liked"]]
    per_day = Counter(d for d, _ in dated)
    if rng == "short_term":
        slots = [today - timedelta(days=27 - i) for i in range(28)]
        slot = lambda d: d   # noqa: E731
        bars = [{"label": d.strftime("%a %-d %b"), "tick": "Today" if d == today else day_label(d) if (today - d).days % 7 == 0 else ""}
                for d in slots]
    else:
        y, m = today.year, today.month
        slots = [date(y + (m - 1 - i) // 12, (m - 1 - i) % 12 + 1, 1) for i in range(5, -1, -1)]
        slot = lambda d: d.replace(day=1)   # noqa: E731
        bars = [{"label": d.strftime("%B %Y") + (" so far" if d == slots[-1] else ""), "tick": d.strftime("%b")} for d in slots]
    kept = [(d, s) for d, s in dated if per_day[d] < IMPORT_DAY and slots[0] <= d <= today]
    n = Counter(slot(d) for d, _ in kept)
    for b, d in zip(bars, slots):
        b["n"] = n[d]
    chart = columns("Songs liked per day" if rng == "short_term" else "Songs liked per month", "songs", bars, thick=rng == "medium_term")
    return {"n": len(kept), "artists": by_artist([s for _, s in kept], 20), "chart": chart,
            "imports": [{"day": day_label(d) + f" {d.year}", "n": c} for d, c in sorted(per_day.items()) if c >= IMPORT_DAY and slots[0] <= d <= today]}


# --- plays ------------------------------------------------------------------------------------------
def plays(con) -> list[dict]:
    """Every logged play, newest first, with its song and its day here."""
    out = []
    for r in con.execute("""SELECT p.rowid AS seen, p.service, p.played_at, p.precision, t.title, t.artists, t.duration_ms, t.extra FROM plays p
                            LEFT JOIN tracks t ON t.service=p.service AND t.service_id=p.track_id
                            ORDER BY p.played_at DESC"""):
        out.append({"service": r["service"], "at": r["played_at"], "exact": r["precision"] == "exact", "day": _day(r["played_at"]),
                    "title": r["title"] or "Unknown song", "artists": _credits(_json(r["artists"], [])),
                    "duration_ms": r["duration_ms"], "image": _json(r["extra"], {}).get("image"), "seen": r["seen"]})
    return out


def latest(log: list[dict], n: int) -> list[dict]:
    """The newest plays. A play known only by its day goes after the last timed play logged before it
    was seen (rows are stored as they are found), instead of sinking to midnight."""
    order, last = {}, 0.0
    for p in sorted(log, key=lambda p: p["seen"]):
        if p["exact"]:
            last = max(last, p["at"])
            order[p["seen"]] = (p["at"], 0)
        else:
            same_day = last and _day(last) == p["day"]
            order[p["seen"]] = (last + .5 if same_day else p["at"], -p["seen"])   # one look lists the newest first
    return sorted(log, key=lambda p: order[p["seen"]], reverse=True)[:n]


def listening(log: list[dict], now: datetime | None = None) -> dict:
    """Plays per day, the last 7 days against the 7 before, and when (hours and weekdays)."""
    today = (now or datetime.now(config.TZ)).date()
    out = {"n": len(log), "ms": sum(p["duration_ms"] or 0 for p in log), "since": {}, "days": [], "week": None,
           "hours": [], "weekdays": [], "exact": 0}
    for p in log:   # newest first, so the last one seen is the first play
        out["since"][p["service"]] = day_label(p["day"], today)
    if not log:
        return out
    first = min(p["day"] for p in log)
    out["first"] = day_label(first, today)
    per_day = Counter((p["day"], p["service"]) for p in log)
    start = max(today - timedelta(days=DAYS_SHOWN - 1), min(first, today - timedelta(days=6)))
    for i in range((today - start).days + 1):
        d = start + timedelta(days=i)
        sp, yt = per_day[(d, "spotify")], per_day[(d, "ytm")]
        out["days"].append({"date": d, "spotify": sp, "ytm": yt, "n": sp + yt, "logged": d >= first})
    week, before = today - timedelta(days=6), today - timedelta(days=13)
    recent = [p for p in log if week <= p["day"] <= today]
    # Compare only services logged through all 7 days before; one that started since would look like
    # more listening. `only` names the service when another had to stay out.
    begun = {svc: min(p["day"] for p in log if p["service"] == svc) for svc in {p["service"] for p in log}}
    fair = {svc for svc, d in begun.items() if d <= before}
    only = next(iter(fair)) if len(fair) == 1 and {p["service"] for p in recent} - fair else None
    out["week"] = {"n": len(recent), "ms": sum(p["duration_ms"] or 0 for p in recent), "artists": by_artist(recent, 5),
                   "only": only, "fair": sum(p["service"] in fair for p in recent),
                   "before": sum(before <= p["day"] < week and p["service"] in fair for p in log) if fair else None}
    exact = [datetime.fromtimestamp(p["at"], config.TZ) for p in log if p["exact"]]
    out["exact"], out["exact_days"] = len(exact), len({t.date() for t in exact})
    if out["exact_days"] >= HOURS_FROM:
        h = Counter(t.hour for t in exact)
        out["hours"] = [h[i] for i in range(24)]
    if exact:
        start = min(t.date() for t in exact)
        if (today - start).days + 1 >= WEEKDAYS_FROM:
            w = Counter(t.weekday() for t in exact)
            out["weekdays"] = [w[i] for i in range(7)]
        else:
            out["weekdays_on"] = day_label(start + timedelta(days=WEEKDAYS_FROM - 1), today)
    return out


# --- Spotify's own top lists ------------------------------------------------------------------------
LONGER = {"short_term": "medium_term", "medium_term": "long_term"}
PERIOD = {"short_term": "4 weeks", "medium_term": "6 months", "long_term": "All time"}


def moves(items: list[dict], longer: list[dict] | None, key) -> list[dict]:
    """Each item with its place now against its place in the longer period's list: +3, -1, 0, or None
    when it is not in that list (Spotify gives 20 places, so that does not make it new)."""
    was = {key(x): i for i, x in enumerate(longer or [])}
    return [{**x, "move": was[key(x)] - i if key(x) in was else None} for i, x in enumerate(items)]


# --- column charts (drawn by the `columns` macro) ---------------------------------------------------
PLOT_TOP, PLOT_H = 20, 140    # px inside the 188 px tall drawing; the axis labels sit under it


def _top(n: int) -> int:
    """A round axis top at or above n that halves into a whole number."""
    if n <= 2:
        return 2
    step = 10 ** math.floor(math.log10(n))
    return next(int(step * k) for k in (1, 2, 3, 4, 5, 6, 8, 10) if step * k >= n and int(step * k) % 2 == 0)


def columns(name: str, unit: str, bars: list[dict], thick: bool = False) -> dict:
    """bars: {label (full), n, tick (under the axis, or ''), note (more for the readout), off (no data)}."""
    top = _top(max((b["n"] for b in bars), default=0))
    slot = 100 / max(1, len(bars))
    best = max(bars, key=lambda b: b["n"], default=None)
    for i, b in enumerate(bars):
        b.update(x=round(i * slot, 3), mid=round((i + .5) * slot, 3), h=round(100 * b["n"] / top, 2),
                 cap=round(PLOT_TOP + PLOT_H * (1 - b["n"] / top) - 7, 1),
                 text=f"{b['n']:,} {unit if b['n'] != 1 else unit.removesuffix('s')}")
        if "ytm" in b:   # two services in one column: Spotify below, YouTube Music on top
            b["h_sp"] = round(100 * (b["n"] - b["ytm"]) / top, 2)
    total = sum(b["n"] for b in bars)
    return {"name": name, "unit": unit, "bars": bars, "top": top, "slot": round(slot, 3), "thick": thick,
            "bar": round(slot * .72, 3), "gap": round(slot * .14, 3),
            "alt": f"{name}: {total:,} {unit}. Most: {best['label']}, {best['n']:,}." if best and best["n"] else f"{name}: none yet."}


def _month_bars(months):
    out = []
    for i, m in enumerate(months):
        start = m["month"] == 1 or (i == 0 and m["month"] <= 9)
        out.append({"label": date(m["year"], m["month"], 1).strftime("%b %Y"), "n": m["n"], "tick": str(m["year"]) if start else ""})
    return out


def _day_bars(days, today):
    n = len(days)
    out = []
    for i, d in enumerate(days):
        back = n - 1 - i
        out.append({"label": d["date"].strftime("%a %-d %b"), "n": d["n"], "ytm": d["ytm"], "old": back >= 7, "off": not d["logged"],
                    "tick": "Today" if back == 0 else day_label(d["date"]) if back % 7 == 0 else "",
                    "note": "Not logged yet" if not d["logged"] else
                    f"{d['spotify']} Spotify, {d['ytm']} YouTube Music" if d["ytm"] else ""})
    return out


def overview(con, rng: str = "long_term") -> dict:
    """Everything on the page except Spotify's own top lists. `rng` only sets `window`."""
    liked, log = songs(con), plays(con)
    hist, heard = history(liked), listening(log)
    today = datetime.now(config.TZ).date()
    per = {r["service"]: r["n"] for r in con.execute("SELECT service, COUNT(*) n FROM likes WHERE removed_at IS NULL GROUP BY service")}
    ages = releases(liked)
    charts = {}
    if hist["months"]:
        charts["months"] = columns("Songs liked per month", "songs", _month_bars(hist["months"]))
    if ages:
        charts["released"] = columns("Liked songs by release year", "songs", ages)
    if heard["days"]:
        charts["days"] = columns("Plays per day", "plays", _day_bars(heard["days"], today))
    if heard["hours"]:
        charts["hours"] = columns("Plays by hour of the day", "plays", [
            {"label": f"{hour_label(h)} to {hour_label((h + 1) % 24)}", "n": n, "tick": hour_label(h) if h % 6 == 0 else ""}
            for h, n in enumerate(heard["hours"])])
    if heard["weekdays"]:
        charts["weekdays"] = columns("Plays by day of the week", "plays", [
            {"label": WEEKDAYS_LONG[i], "n": n, "tick": WEEKDAYS[i]} for i, n in enumerate(heard["weekdays"])], thick=True)
    recent = [{**p, "when_day": "Today" if p["day"] == today else "Yesterday" if p["day"] == today - timedelta(days=1)
               else day_label(p["day"], today),
               "clock": datetime.fromtimestamp(p["at"], config.TZ).strftime("%-I:%M %p %Z")} for p in latest(log, 10)]
    return {"songs": len(liked), "artists": len({a.casefold() for s in liked for a in s["artists"]}), "likes": per,
            "both": sum(len(s["services"]) == 2 for s in liked), "library_ms": sum(s["duration_ms"] or 0 for s in liked),
            "window": window(liked, rng), "released": ages, "history": hist, "top_liked": by_artist(liked, 20), "heard": heard, "recent": recent,
            "charts": charts, "zone": datetime.now(config.TZ).tzname()}


# --- a sentence over each part, from the same numbers -------------------------------------------------
def headlines(s: dict, rng: str) -> dict:
    """What each part of the page says, in one line; a part with too little to say has none."""
    out = {}
    h, w, heard = s["history"], s["window"], s["heard"]
    n = w["n"] if w else h["n"]
    span = {"short_term": "in the last 4 weeks", "medium_term": "in the last 6 months"}.get(rng)
    if span:
        out["liked"] = f"{n:,} new {'song' if n == 1 else 'songs'} {span}" if n else f"No new songs {span}"
    elif n:
        best = max(h["months"], key=lambda m: m["n"])
        out["liked"] = f"{date(best['year'], best['month'], 1).strftime('%B %Y')} was your biggest month"
    ages = s["released"]
    total = sum(b["n"] for b in ages)
    if total >= 10:
        got = 0
        for b in reversed(ages):
            got += b["n"]
            if got * 2 >= total:
                out["released"] = f"Half your songs came out in {b['label']} or later" if b["label"].isdigit() else f"Half your songs came out {b['label'].lower()}"
                break
    if heard["week"]:
        k = heard["week"]["n"]
        out["heard"] = f"{k:,} {'play' if k == 1 else 'plays'} in the last 7 days"
    if heard["hours"]:
        at = max(range(24), key=lambda i: heard["hours"][i])
        out["hours"] = f"You listen most around {hour_label(at)}"
    if heard["weekdays"]:
        out["weekdays"] = f"{WEEKDAYS_LONG[max(range(7), key=lambda i: heard['weekdays'][i])]} is your biggest day"
    return out
