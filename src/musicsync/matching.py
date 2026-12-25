"""Find the same song on the other service.

A candidate must have the same core title (versions like "Extended Mix" split off) and a shared
artist; the version and length then decide between auto-matching and asking. Spotify -> YTM looks in your own YouTube Music library first, then searches
YouTube (YTM has no ISRC); YTM -> Spotify searches with ISRC and track:/artist: filters. Results are cached in track_matches, so each song is only
searched once; low scores go to the review list instead of being added."""
from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher

from . import db

AUTO = 0.82     # add without asking
REVIEW = 0.6    # show in the review list
RETRY_NONE = 30 * 86400   # songs not found are looked up again after this

_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*(remaster|version|edit|mono|stereo|deluxe|feat\.?|ft\.?|with |from |official|audio|video|lyric)[^\)\]]*[\)\]]",
    re.I)
_DASH = re.compile(r"\s+-\s+.*(remaster|version|edit|live|mono|stereo|from).*$", re.I)
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", re.I)


def _fold(s: str) -> str:
    """Latin text loses its accents ("Beyoncé" -> "beyonce"); other scripts (Devanagari, Arabic,
    Cyrillic…) are kept whole, vowel signs included, in one canonical form."""
    s = unicodedata.normalize("NFKC", s or "")
    if any(c.isalpha() and ord(c) > 0x24F for c in s):
        return s
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def clean(s: str) -> str:
    s = _fold(s)
    s = _NOISE.sub("", s)
    s = _DASH.sub("", s)
    s = _FEAT.sub("", s)
    s = "".join(" " if unicodedata.category(c)[0] in "PSZ" else c for c in s.lower())   # punctuation out, marks kept
    return re.sub(r"\s+", " ", s).strip()


# a sing-along or sound-alike recording of someone else's song
_KARAOKE = re.compile(r"karaoke|in the style of|made famous by|originally performed|tribute|\bcovers?\b|\bwe love\b|lullab|string quartet", re.I)

# words that make a different recording of the same song (kept for callers that check a title alone)
_VARIANT = re.compile(r"\b(remix|mix|live|acoustic|unplugged|lofi|lo fi|slowed|reverb|sped up|instrumental|karaoke|cover|mashup|reprise|version)\b")

# bracket or dash parts that name no different recording: the same song, labelled differently
_NEUTRAL = re.compile(
    r"remaster|feat\.?|\bft\.?|featuring|\bwith\b|\bfrom\b|\bprod\b|official|\baudio\b|\bvideo\b|lyric|visuali[sz]er|"
    r"explicit|\bclean\b|radio edit|single version|album version|original mix|original version|\bmono\b|\bstereo\b|"
    r"bonus track|deluxe|\bhd\b|\bhq\b|\b4k\b|\bmv\b|\bost\b|soundtrack", re.I)
_PARTS = re.compile(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]")
_DASHES = re.compile(r"\s*[-\u2013\u2014]\s+|\s+[-\u2013\u2014]\s*|\s*\|\s*|\s+//\s+")
_TAIL = re.compile(r"\s+(reprise|remix|acoustic|unplugged|live|instrumental|extended|extended mix|slowed|reverb|lofi)$")
TITLE_GATE = 0.85   # core titles at least this alike, or it is another song
DUR_AUTO = 10       # seconds: further apart than this, a person decides


_VERSION_WORD = re.compile(r"\b(remix|remixed|mix|live|acoustic|unplugged|lofi|lo fi|slowed|reverb|sped up|instrumental|"
                           r"reprise|reprised|extended|cover|karaoke|mashup|duet|female|male|short|demo|8d|bpm|acapella|a cappella|unreleased|leak|stem)\b", re.I)


def _prefix_artist(bits: list[str], names: set[str]) -> bool:
    """Is the first dash part of a video title its artist ("Wild Nothing - Paradise")?"""
    if len(bits) < 2 or not names:
        return False
    first = _FEAT.sub("", bits[0])
    b0 = clean(first)
    return bool(b0) and (b0 in names or _artists([first]) <= names or any(f" {b0} " in f" {n} " for n in names))


def split(title: str, artists=()) -> tuple[str, frozenset]:
    """("Are You with Me - Extended Mix") -> ("are you with me", {"extended mix"}): the song's own
    name, and what makes this recording different (remix, live, extended…). Labels that change
    nothing (Remastered, feat. X, From "Film", Radio Edit, Official Video) are dropped; a video's
    "Artist - Title" loses its artist when `artists` names it."""
    t = _fold(title or "")
    parts = _PARTS.findall(t)
    t = _PARTS.sub(" ", t)
    bits = [b for b in _DASHES.split(t) if b.strip()] or [""]
    names = _artists(artists)
    if _prefix_artist(bits, names):
        bits = bits[1:]
    core, parts = bits[0], parts + bits[1:]
    core = clean(_FEAT.sub("", core).replace("&", " and "))
    core = re.sub(r"\btitle track\b", " ", core).strip()
    for n in sorted(names, key=len, reverse=True):   # "LOCK SIDHU MOOSE WALA" -> "lock"
        if core.endswith(" " + n):
            core = core[: -len(n) - 1].strip()
    tail = _TAIL.search(core)                     # "Khaare Raste Reprise"
    if tail and tail.start() > 0:
        core, parts = core[:tail.start()].strip(), parts + [tail.group(1)]
    version = set()
    for part in parts:
        if not part.strip():
            continue
        if not _VERSION_WORD.search(part) and (_NEUTRAL.search(part) or re.search(r"title track", part, re.I)):
            continue
        v = clean(part)
        v = re.sub(r"\b(version|the|official|audio|video|music|lyrics?|feat|ft|prod|by)\b", " ", v)
        v = re.sub(r"\s+", " ", v).strip()
        if v:
            version.add(v)
    return core, frozenset(version)


def _side_artists(t: dict, names) -> list[str]:
    """A track's artists, plus the "Artist" of an "Artist - Title" video title."""
    bits = [b for b in _DASHES.split(_PARTS.sub(" ", _fold(t.get("title") or ""))) if b.strip()]
    extra = [_FEAT.sub("", bits[0])] if _prefix_artist(bits, _artists(names)) else []
    return list(t.get("artists") or []) + extra


_JOIN = re.compile(r"\s*(?:,|&|\||/| x | and | vs\.? | feat\.? | ft\.? |(?<=\w)-(?=\w)| - )\s*", re.I)


def _artists(names) -> set[str]:
    """"Yashraj, Burrah & Dropped Out" and ["Yashraj", "Burrah"] should overlap; "The Black Eyed
    Peas" is "Black Eyed Peas"."""
    out = set()
    for n in names:
        for p in _JOIN.split(n or ""):
            p = re.sub(r"^the\s+|\s+the$", "", clean(p.replace("$", "s")))   # "Mi$HNRZ"
            if p:
                out.add(p)
    return out


def _flat(title) -> str:
    """Letters and digits only: "Dilli-6" and "Dilli - 6" are the same, "(Radio Edit)" is kept."""
    return "".join(ch for ch in _fold(title or "").lower() if unicodedata.category(ch)[0] in "LNM")


def _latin(names) -> bool:
    return all(not (c.isalpha() and ord(c) > 0x24F) for n in names for c in n)


def artist_match(src_names, cand_names) -> float | None:
    """1 = a shared artist, 0.9 = the same name spelled a little differently, 0.5 = one name inside
    the other ("Sparsh" / "Sparsh Shrivastava", but also "Gemini" / "Gemini Haze"), 0 = someone
    else, None = can't tell (no artist given, or written in another script)."""
    sa, ca = _artists(src_names), _artists(cand_names)
    if not sa or not ca or not _latin(sa | ca):
        return None
    if sa & ca:
        return 1.0
    for a in sa:
        for b in ca:   # "Gemini" and "Gemini Haze" are different artists: same number of words only
            if len(a.split()) == len(b.split()) and SequenceMatcher(None, a, b).ratio() >= 0.9:
                return 0.9
    if SequenceMatcher(None, " ".join(sorted(sa)), " ".join(sorted(ca))).ratio() >= 0.9:
        return 0.9
    if any(f" {a} " in f" {b} " or f" {b} " in f" {a} " for a in sa for b in ca):
        return 0.5
    return 0.0


def _text(t: dict) -> str:
    return (t.get("title") or "") + " " + " ".join(t.get("artists") or [])


def score(src: dict, cand: dict) -> float:
    """At least AUTO: the same recording (title, artist and version agree; length within 10 s).
    REVIEW to AUTO: the same song and artist but a person decides (another version or length).
    Below REVIEW: another song, another artist, or a karaoke or cover version - never shown."""
    if src.get("isrc") and src.get("isrc") == cand.get("isrc"):
        return 1.0
    names = list(src.get("artists") or []) + list(cand.get("artists") or [])
    c1, v1 = split(src.get("title"), names)
    c2, v2 = split(cand.get("title"), names)
    if not c1 or not c2:
        return 0.0
    if bool(_KARAOKE.search(_text(cand))) != bool(_KARAOKE.search(_text(src))):
        return 0.3   # a tribute or karaoke recording is only ever the same as another one
    if _flat(src.get("title")) == _flat(cand.get("title")):   # "Dilli-6" / "Dilli - 6"
        c1, v1, c2, v2 = c1, v1, c1, v1
    a = artist_match(_side_artists(src, names), _side_artists(cand, names))
    d1, d2 = src.get("duration_ms"), cand.get("duration_ms")
    diff = abs(d1 - d2) / 1000 if d1 and d2 else None
    t = 1.0 if c1 == c2 else SequenceMatcher(None, c1, c2).ratio()
    if t < TITLE_GATE:
        inside = f" {c1} " in f" {c2} " or f" {c2} " in f" {c1} "   # "Itni Si Baat" / "Itni Si Baat Hain"
        extra = abs(len(c1.split()) - len(c2.split()))
        close = diff is not None and (diff <= 3 and extra <= 3 or diff <= 20 and extra <= 2)
        if not (inside and close and a and a >= 0.9 and v1 == v2):
            return round(0.4 * t, 3)
        return REVIEW
    if a == 0.0:
        return 0.45
    if a is None and not (v1 == v2 and (diff is None or diff <= 3)):
        return 0.45   # no artist named at all ("Stayin Alive (128 Bpm)"): only a twin is worth asking about
    if a == 0.5:   # one name inside the other: the same artist only when the length agrees too
        if diff is None or diff > DUR_AUTO:
            return 0.45
        if not (t == 1.0 and v1 == v2 and diff <= 3):
            return REVIEW
    dur = 0.6 if diff is None else 1.0 if diff <= 3 else 0.8 if diff <= DUR_AUTO else 0.3 if diff <= 30 else 0.0
    same_version = v1 == v2
    total = 0.5 * t + 0.3 * (0.7 if a is None else a) + 0.1 * same_version + 0.1 * dur
    if a is None:   # no artist to compare: only an exact title, version and length is taken as is
        auto = t == 1.0 and same_version and diff is not None and diff <= 3
    else:
        auto = t >= 0.95 and same_version and (diff is None or diff <= DUR_AUTO)
    if a and artist_match(src.get("artists") or [], cand.get("artists") or []) in (0.0, None):
        # someone else's upload ("Bee Gees - Stayin' Alive (Lyrics)" by a lyrics channel): asked about
        # only when it is the very same recording, never an instrumental, acapella or leak
        if not same_version or diff is None or diff > DUR_AUTO:
            return 0.45
        auto = False
    # asked about: kept in order (same version and closer length first) between REVIEW and AUTO
    total = max(total, AUTO) if auto else round(REVIEW + (AUTO - 0.011 - REVIEW) * min(total, 1.0), 3)
    return round(total, 3)


def cached(con, from_service, source_id):
    r = con.execute("SELECT * FROM track_matches WHERE from_service=? AND source_id=?",
                    (from_service, source_id)).fetchone()
    return dict(r) if r else None


def known_pair(con, from_service, source_id):
    """A match the other direction already found (e.g. liked on both sides)."""
    col_src, col_dst = ("spotify_id", "ytm_id") if from_service == "spotify" else ("ytm_id", "spotify_id")
    r = con.execute(f"SELECT {col_dst} AS dst FROM track_matches WHERE {col_src}=? AND status='ok' AND {col_dst} IS NOT NULL",
                    (source_id,)).fetchone()
    return r["dst"] if r else None


def save(con, from_service, src_id, best, conf, status, cands, method="search"):
    sp, yt = (src_id, best["id"] if best else None) if from_service == "spotify" else (best["id"] if best else None, src_id)
    con.execute(
        """INSERT INTO track_matches (spotify_id, ytm_id, confidence, method, status, from_service, source_id, candidates, updated)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(from_service, source_id) DO UPDATE SET spotify_id=excluded.spotify_id, ytm_id=excluded.ytm_id,
             confidence=excluded.confidence, method=excluded.method, status=excluded.status,
             candidates=excluded.candidates, updated=excluded.updated""",
        (sp, yt, conf, method, status, from_service, src_id,
         json.dumps([{**c, "score": s} for c, s in cands[:5]]), db.now()))


def find_local(con, src: dict, sp):
    """A YouTube Music song matched against Spotify songs already known here, without a search.
    Returns (spotify_id or None, scored local candidates)."""
    local = sorted(((c, score(src, c)) for c in getattr(sp, "local_candidates", lambda s: [])(src)), key=lambda x: -x[1])
    if local and local[0][1] >= AUTO:
        save(con, "ytm", src["id"], local[0][0], local[0][1], "ok", local, method="library")
        return local[0][0]["id"], local
    return None, local


def find(con, from_service: str, src: dict, sp, ytm):
    """Return (other_id or None, status). Uses the cache; searches the other service if needed."""
    c = cached(con, from_service, src["id"])
    stale_none = c and c["status"] == "none" and db.now() - c["updated"] > RETRY_NONE
    if c and not stale_none:
        other = c["ytm_id"] if from_service == "spotify" else c["spotify_id"]
        return (other if c["status"] == "ok" else None), c["status"]
    pair = known_pair(con, from_service, src["id"])
    if pair:
        save(con, from_service, src["id"], {"id": pair}, 1.0, "ok", [], method="pair")
        return pair, "ok"
    if not (src["title"] or "").strip():   # a song Spotify took down has no title left: nothing to search for
        save(con, from_service, src["id"], None, 0.0, "none", [])
        return None, "none"

    artist = src["artists"][0] if src["artists"] else ""
    cands = []
    if from_service == "spotify":
        # your own YouTube Music library first: free, and the right version when you have it
        local = sorted(((c, score(src, c)) for c in ytm.local_candidates(src)), key=lambda x: -x[1])
        if local and local[0][1] >= AUTO:
            save(con, from_service, src["id"], local[0][0], local[0][1], "ok", local, method="library")
            return local[0][0]["id"], "ok"
        cands += [c for c, _ in local[:5]]
        q = f"{src['title']} {artist}".strip()
        cands += ytm.search_songs(q, limit=10)  # may raise QuotaOut: caller retries tomorrow
        if getattr(ytm, "cheap_search", False):   # searches through the Mac cost nothing: look wider
            core = f"{split(src['title'])[0]} {artist}".strip()
            if not _passes(src, cands, AUTO) and core.lower() != q.lower():
                cands += ytm.search_songs(core, limit=10)        # "Are You with Me" for its Extended Mix
            if not _passes(src, cands, AUTO) and split(src["title"])[0]:
                cands += ytm.search_songs(split(src["title"])[0], limit=10)   # the title alone, artist checked after
            if not _passes(src, cands, REVIEW):
                cands += ytm.search_songs(q, limit=10, kind="videos")   # songs only on YouTube as a video
    else:
        # songs Spotify already gave us (your library, playlists, earlier searches) first: free
        hit, local = find_local(con, src, sp)
        if hit:
            return hit, "ok"
        cands += [c for c, _ in local[:5]]
        if src.get("isrc"):
            cands += sp.search_tracks(f"isrc:{src['isrc']}", limit=5)
        t = split(src["title"])[0].replace('"', "") or clean(src["title"]).replace('"', "")
        found = sp.search_tracks(f'track:"{t}" artist:"{artist}"' if artist else f'track:"{t}"', limit=10)
        cands += found
        if not _passes(src, cands, REVIEW):
            cands += sp.search_tracks(f"{t} {artist}".strip(), limit=10)

    other_service = "ytm" if from_service == "spotify" else "spotify"
    seen, scored = set(), []
    for cand in cands:
        if cand["id"] in seen:
            continue
        seen.add(cand["id"])
        db.upsert_track(con, other_service, cand)
        scored.append((cand, score(src, cand)))
    full = _flat(src["title"])   # ties: the same label ("Radio Edit") first, then YouTube Music's own song
    scored.sort(key=lambda x: (-x[1], -SequenceMatcher(None, full, _flat(x[0]["title"])).ratio(), -_official(x[0])))
    scored = [x for x in scored if x[1] >= REVIEW]   # other songs are never offered
    auto = [x for x in scored if x[1] >= AUTO]
    if auto:
        # an official song or video that passes beats a closer-scoring upload by anyone
        best, conf = next((x for x in auto if _official(x[0])), auto[0])
        if _fan_upload(best):   # nothing official passes: a person decides (Dec 24: fan "lyrics" uploads)
            save(con, from_service, src["id"], best, conf, "review", scored)
            return None, "review"
        save(con, from_service, src["id"], best, conf, "ok", scored)
        return best["id"], "ok"
    if scored and scored[0][1] >= REVIEW:
        save(con, from_service, src["id"], scored[0][0], scored[0][1], "review", scored)
        return None, "review"
    save(con, from_service, src["id"], None, 0.0, "none", [])   # quietly: looked up again after RETRY_NONE
    return None, "none"


def _official(t: dict) -> int:
    """YouTube Music's own song beats the artist's music video, which beats anyone's upload."""
    kind = (t.get("extra") or {}).get("video_type") if isinstance(t.get("extra"), dict) else None
    # "song" is the official API's word for a label's upload ("Provided to YouTube by")
    return {"MUSIC_VIDEO_TYPE_ATV": 2, "song": 2, "MUSIC_VIDEO_TYPE_OMV": 1}.get(kind, 0)


def _fan_upload(t: dict) -> bool:
    """Someone's own upload of a song (YouTube Music says UGC): fan lyric videos, re-uploads."""
    return isinstance(t.get("extra"), dict) and t["extra"].get("video_type") == "MUSIC_VIDEO_TYPE_UGC"


def _passes(src, cands, floor) -> bool:
    return any(score(src, c) >= floor for c in cands)


def resolve(con, from_service, source_id, other_id: str | None) -> None:
    """Manual decision from the review list: other_id = chosen candidate, None = no match."""
    if other_id:
        sp, yt = (source_id, other_id) if from_service == "spotify" else (other_id, source_id)
        con.execute("UPDATE track_matches SET spotify_id=?, ytm_id=?, status='ok', method='manual', confidence=1.0, updated=? "
                    "WHERE from_service=? AND source_id=?", (sp, yt, db.now(), from_service, source_id))
    else:
        con.execute("UPDATE track_matches SET status='rejected', updated=? WHERE from_service=? AND source_id=?",
                    (db.now(), from_service, source_id))
    con.commit()
