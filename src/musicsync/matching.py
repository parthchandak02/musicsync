"""Find the same song on the other service.

Score = title similarity (after stripping "Remastered", "feat." and the like) + artist overlap +
duration closeness. Spotify -> YTM looks in your own YouTube Music library first, then searches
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
_KARAOKE = re.compile(r"karaoke|in the style of|made famous by|originally performed|tribute to", re.I)

# words that make a different recording of the same song
_VARIANT = re.compile(r"\b(remix|mix|live|acoustic|unplugged|lofi|lo fi|slowed|reverb|sped up|instrumental|karaoke|cover|mashup|reprise|version)\b")


def _sim(a: str, b: str) -> float:
    a, b = clean(a), clean(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r = SequenceMatcher(None, a, b).ratio()
    if f" {a} " in f" {b} " or f" {b} " in f" {a} ":   # whole words only: "love" is not in "lovely"
        r = max(r, 0.9)
    if set(_VARIANT.findall(a)) != set(_VARIANT.findall(b)):   # a remix is not the original
        r = min(r, 0.6)
    return r


_JOIN = re.compile(r"\s*(?:,|&| x | and | feat\.? | ft\.? )\s*", re.I)


def _artists(names) -> set[str]:
    """"Yashraj, Burrah & Dropped Out" and ["Yashraj", "Burrah"] should overlap."""
    return {clean(p) for n in names for p in _JOIN.split(n or "")} - {""}


def score(src: dict, cand: dict) -> float:
    title = _sim(src["title"], cand["title"])
    sa = _artists(src["artists"])
    ca = _artists(cand["artists"])
    stranger = False   # no artist in common, both written in Latin letters: someone else's recording
    if sa and ca:
        overlap = len(sa & ca) / min(len(sa), len(ca))
        if not overlap:  # names can be joined differently ("A & B" vs ["A","B"])
            overlap = max(_sim(" ".join(sorted(sa)), " ".join(sorted(ca))), 0.0)
            stranger = overlap <= 0.7 and all(a.isascii() for a in sa | ca)
            overlap = overlap if overlap > 0.7 else overlap * 0.5
    else:
        overlap = 0.5
    d1, d2 = src.get("duration_ms"), cand.get("duration_ms")
    if d1 and d2:
        diff = abs(d1 - d2) / 1000
        dur = 1.0 if diff <= 3 else 0.8 if diff <= 8 else 0.4 if diff <= 20 else 0.0
    else:
        dur = 0.6
    total = 0.5 * title + 0.35 * overlap + 0.15 * dur
    if stranger:   # a cover by another artist is not worth asking about
        total = min(total, REVIEW - 0.05)
    cand_text = cand["title"] + " " + " ".join(cand.get("artists") or [])
    if _KARAOKE.search(cand_text) and not _KARAOKE.search(src["title"] + " " + " ".join(src.get("artists") or [])):
        total = min(total, REVIEW - 0.1)
    if title < 0.7:  # a different song by the same artist must never pass
        total = min(total, title * 0.8)
    elif title < 0.9:  # close but not the same title ("Love" / "Lovely"): a person decides
        total = min(total, title)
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

    artist = src["artists"][0] if src["artists"] else ""
    cands = []
    if from_service == "spotify":
        # your own YouTube Music library first: free, and the right version when you have it
        local = sorted(((c, score(src, c)) for c in ytm.local_candidates(src)), key=lambda x: -x[1])
        if local and local[0][1] >= AUTO:
            save(con, from_service, src["id"], local[0][0], local[0][1], "ok", local, method="library")
            return local[0][0]["id"], "ok"
        cands += [c for c, _ in local[:5]]
        cands += ytm.search_songs(f"{src['title']} {artist}", limit=10)  # may raise QuotaOut: caller retries tomorrow
    else:
        # songs Spotify already gave us (your library, playlists, earlier searches) first: free
        hit, local = find_local(con, src, sp)
        if hit:
            return hit, "ok"
        cands += [c for c, _ in local[:5]]
        if src.get("isrc"):
            cands += sp.search_tracks(f"isrc:{src['isrc']}", limit=5)
        t = clean(src["title"]).replace('"', "")
        found = sp.search_tracks(f'track:"{t}" artist:"{artist}"' if artist else f'track:"{t}"', limit=10)
        cands += found
        if not found:
            cands += sp.search_tracks(f"{t} {artist}", limit=10)

    other_service = "ytm" if from_service == "spotify" else "spotify"
    seen, scored = set(), []
    for cand in cands:
        if cand["id"] in seen:
            continue
        seen.add(cand["id"])
        db.upsert_track(con, other_service, cand)
        scored.append((cand, score(src, cand)))
    scored.sort(key=lambda x: -x[1])
    if scored and scored[0][1] >= AUTO:
        best, conf = scored[0]
        save(con, from_service, src["id"], best, conf, "ok", scored)
        return best["id"], "ok"
    if scored and scored[0][1] >= REVIEW:
        save(con, from_service, src["id"], scored[0][0], scored[0][1], "review", scored)
        return None, "review"
    save(con, from_service, src["id"], None, scored[0][1] if scored else 0.0, "none", scored)
    return None, "none"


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
