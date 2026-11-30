"""Trend research + multi-source verification. Never guesses on ambiguous matches."""
import datetime as dt
import random
import re
import urllib.parse

from . import config
from .http import get
from .state import norm, used_titles

WIKI = "https://en.wikipedia.org/w/api.php"
INDIA_LANGS = {"hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "ur", "gu"}
PLOT_KEYS = ("plot", "synopsis", "premise", "story", "summary", "plot summary", "storyline", "overview")
EXTRA_KEYS = ("cast", "characters", "production", "development", "reception", "release", "themes",
              "music", "legacy", "background", "critical reception", "voice cast", "casting", "analysis")


# ---------------- catalogs ----------------
def anilist(country, fmts):
    q = """query($c:CountryCode,$f:[MediaFormat]){Page(perPage:25){media(type:ANIME,sort:TRENDING_DESC,
    countryOfOrigin:$c,format_in:$f,isAdult:false){id title{romaji english} startDate{year}
    countryOfOrigin format genres popularity trending episodes siteUrl}}}"""
    d = get("https://graphql.anilist.co", json_body={"query": q, "variables": {"c": country, "f": fmts}})
    out = []
    for m in d["data"]["Page"]["media"]:
        t = m["title"]["english"] or m["title"]["romaji"]
        out.append(dict(title=t, alt=m["title"]["romaji"], year=(m["startDate"] or {}).get("year"),
                        country=m["countryOfOrigin"], kind=m["format"], genres=m["genres"],
                        popularity=m["popularity"], catalog="AniList", url=m["siteUrl"], hint="anime"))
    return out


def jikan_fallback():
    d = get("https://api.jikan.moe/v4/top/anime", params={"filter": "airing", "sfw": "true", "limit": 25})
    return [dict(title=m.get("title_english") or m["title"], alt=m["title"], year=m.get("year"),
                 country="JP", kind=m.get("type"), genres=[g["name"] for g in m.get("genres", [])],
                 popularity=m.get("members", 0), catalog="Jikan/MyAnimeList", url=m["url"], hint="anime")
            for m in d["data"]]


def tmdb(path, **p):
    if not config.TMDB_ENABLED:
        raise RuntimeError("TMDB_API_KEY / TMDB_API_READ_ACCESS_TOKEN missing")
    if config.TMDB_TOKEN:
        return get("https://api.themoviedb.org/3" + path, params=p, headers={"Authorization": f"Bearer {config.TMDB_TOKEN}"})
    return get("https://api.themoviedb.org/3" + path, params={"api_key": config.TMDB_KEY, **p})


def _tm(r, kind, hint):
    date = r.get("release_date") or r.get("first_air_date") or ""
    return dict(title=r.get("title") or r.get("name"), alt=r.get("original_title") or r.get("original_name"),
                year=int(date[:4]) if date[:4].isdigit() else None, country=r.get("original_language"),
                kind=kind, genres=r.get("genre_ids", []), popularity=r.get("popularity", 0),
                catalog="TMDB", url=f"https://www.themoviedb.org/{kind}/{r['id']}", hint=hint)


INDIA_NAMES = {"hindi", "tamil", "telugu", "malayalam", "kannada", "bengali", "marathi", "punjabi", "urdu", "gujarati"}


def _tvmaze_item(m):
    net = m.get("network") or m.get("webChannel") or {}
    country = ((net.get("country") or {}).get("code")) or {"English": "US", "Korean": "KR", "Japanese": "JP", "Chinese": "CN", "Thai": "TH", "Spanish": "ES", "Turkish": "TR"}.get(m.get("language") or "", "")
    return dict(title=m.get("name"), alt=m.get("name"), year=int(m["premiered"][:4]) if (m.get("premiered") or "")[:4].isdigit() else None, country=country,
                language=m.get("language") or "", kind="tv", genres=m.get("genres") or [], popularity=(m.get("weight") or 0) + ((m.get("rating") or {}).get("average") or 0) * 10,
                catalog="TVmaze", url=m.get("url") or f"https://www.tvmaze.com/shows/{m.get('id')}", hint="TV series")


def tvmaze_candidates(category, pages=(0, 1, 2)):
    """Free, key-less catalog for live-action series. Drama = Drama genre; TV Series = any other scripted series. Indian and animated titles are excluded."""
    out = []
    for pg in pages:
        try:
            shows = get("https://api.tvmaze.com/shows", params={"page": pg})
        except Exception:
            continue
        for m in shows:
            g = m.get("genres") or []
            if m.get("type") not in ("Scripted", None) or (m.get("language") or "").lower() in INDIA_NAMES or "Anime" in g:
                continue
            if m.get("status") == "In Development" or not m.get("premiered"):
                continue
            is_drama = "Drama" in g
            if (category == "Drama") != is_drama:
                continue
            out.append(_tvmaze_item(m))
    return out


def wikidata_film(title):
    """Key-less movie lookup (Wikidata): exact label match only; returns a candidate or None. Animated films are routed to 'Cartoon'."""
    d = get("https://www.wikidata.org/w/api.php", params=dict(action="wbsearchentities", search=title, language="en", type="item", limit=8, format="json"))
    ids = [x["id"] for x in d.get("search", []) if norm(x.get("label", "")) == norm(title)]
    if not ids:
        return None
    ents = get("https://www.wikidata.org/w/api.php", params=dict(action="wbgetentities", ids="|".join(ids), props="claims|labels", format="json"))["entities"]
    best = None
    for qid in ids:
        cl = ents.get(qid, {}).get("claims", {})
        inst = {c["mainsnak"].get("datavalue", {}).get("value", {}).get("id") for c in cl.get("P31", [])}
        if not inst & {"Q11424", "Q202866", "Q24862", "Q229390"}:  # film, animated film, short/3D film variants
            continue
        yr = None
        for c in cl.get("P577", []):
            t = c["mainsnak"].get("datavalue", {}).get("value", {}).get("time", "")
            if t[1:5].isdigit():
                yr = int(t[1:5])
                break
        cc = {c["mainsnak"].get("datavalue", {}).get("value", {}).get("id") for c in cl.get("P495", [])}
        country = "IN" if cc & {"Q668"} else ""
        cand = dict(title=title, alt=title, year=yr, country=country, kind="movie", genres=["Animation"] if "Q202866" in inst else [], popularity=0, catalog="Wikidata",
                    url=f"https://www.wikidata.org/wiki/{qid}", hint="film", category="Cartoon" if "Q202866" in inst else "International Movies")
        if best:  # two different films with this exact title: ambiguous, never guess
            return None
        best = cand
    return best


def candidates(category):
    if category in ("Drama", "TV Series"):
        return tvmaze_candidates(category)
    if category == "Anime":
        try:
            return anilist("JP", ["TV", "MOVIE", "ONA", "OVA"])
        except Exception:
            return jikan_fallback()
    if category == "Donghua":
        return anilist("CN", ["TV", "MOVIE", "ONA"])
    if category == "Cartoon":
        r = tmdb("/discover/tv", with_genres=16, sort_by="popularity.desc")["results"]
        return [_tm(x, "tv", "TV series") for x in r if x.get("original_language") not in {"ja", "zh", "hi"}]
    if category == "3D Animation":
        kw = tmdb("/search/keyword", query="computer animation")["results"]
        ids = "|".join(str(k["id"]) for k in kw[:3]) or ""
        r = tmdb("/discover/movie", with_genres=16, with_keywords=ids, sort_by="popularity.desc")["results"]
        return [_tm(x, "movie", "film") for x in r if x.get("original_language") not in INDIA_LANGS]
    if category == "International Movies":
        r = tmdb("/discover/movie", sort_by="popularity.desc", without_genres="16,99,10770",
                 **{"vote_count.gte": 300})["results"]
        return [_tm(x, "movie", "film") for x in r if x.get("original_language") not in INDIA_LANGS]
    raise ValueError(category)


# ---------------- wikipedia verification ----------------
def _base(t):
    return norm(re.sub(r"\(.*?\)", "", t or ""))


_WRONG_FORM = re.compile(r"\((?:[^)]*\b)?(manga|novel|light novel|video game|game|album|song|band|soundtrack|film series|character|franchise|comics?|disambiguation)\)", re.I)


def _lead_ok(text, c):
    """Does the article lead describe the right kind of work (an anime series vs the manga it is based on, a film vs a series)?"""
    lead = text[:900].lower()
    first = re.split(r"(?<=[a-z0-9\)])\.\s", text[:700], maxsplit=1)[0].lower()
    if "may refer to" in lead[:300]:
        return False
    hint = c.get("hint", "")
    if hint.startswith("anime"):
        if not re.search(r"anime|animated", lead):
            return False
        if re.search(r"\b(manga|light novel|visual novel|video game|novel)\b", first) and not re.search(r"anime (television )?(series|film)|animated (television )?series|television anime", first):
            return False  # the source work (manga/novel), not the anime
        if hint == "anime film" and "film" not in lead[:400]:
            return False
        if hint == "anime" and re.search(r"\banime film\b|\banimated film\b", first) and not re.search(r"series", first):
            return False
    return True


def wiki_lookup(c):
    """Identity check: article title must equal the catalog title/alias, describe the right kind of work, and mention the release year.

    Network/API failures raise (they are never a 'no article' result)."""
    names = [n for n in dict.fromkeys([c.get("title"), c.get("alt"), *(c.get("aliases") or [])]) if n]
    hint = c.get("hint", "")
    suffix = ["(anime)", "(TV series)", "(anime series)"] if hint == "anime" else ["(anime film)", "(film)"] if hint == "anime film" else ["(TV series)", "(film)"]
    for name in names[:4]:
        cand = [f"{name} {x}" for x in suffix] + [name]  # exact article titles first (cheap, unambiguous), then search hits
        hits = get(WIKI, params=dict(action="query", list="search", srsearch=f"{name} {hint}", srlimit=6, format="json"))["query"]["search"]
        cand += [h["title"] for h in hits if _base(h["title"]) == _base(name)]
        tried = set()
        for t in cand:
            if t in tried or _WRONG_FORM.search(t):
                continue
            tried.add(t)
            d = get(WIKI, params=dict(action="query", prop="extracts", explaintext=1, redirects=1, exsectionformat="wiki", titles=t, format="json"))
            page = next(iter(d["query"]["pages"].values()))
            text = page.get("extract", "")
            if not text or "missing" in page or _base(page.get("title")) != _base(name) or _WRONG_FORM.search(page.get("title", "")):
                continue
            if c.get("year") and str(c["year"]) not in text[:4000]:
                continue  # ambiguous: do not guess
            if not _lead_ok(text, c):
                continue
            return page["title"], text
    return None, None


def split_sections(text):
    parts = re.split(r"\n==+ *(.+?) *==+ *\n", "\n" + text)
    secs = {}
    for i in range(1, len(parts), 2):
        k = parts[i].strip().lower()
        secs[k] = (secs.get(k, "") + "\n" + parts[i + 1]).strip()
    return parts[0].strip(), secs


def pageviews(title, days=30):
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    t = urllib.parse.quote(title.replace(" ", "_"), safe="")
    try:
        d = get("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
                f"{t}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
        return sum(i["views"] for i in d["items"])
    except Exception:
        return 0


def verify(c, platform, strict=False):
    """Wikipedia confirmation + source text. ``strict`` raises InsufficientSource with the reason instead of returning None."""
    wt, text = wiki_lookup(c)
    if not wt:
        if strict:
            raise InsufficientSource(f"Found '{c['title']}' in {c['catalog']}, but no Wikipedia article for this exact work ({c.get('year') or 'year unknown'}) could be confirmed")
        return None
    intro, secs = split_sections(text)
    plot = "\n".join(v for k, v in secs.items() if k in PLOT_KEYS or k.startswith("plot"))
    extras = {k: v for k, v in secs.items() if k in EXTRA_KEYS and v}
    total = len(plot) + len(intro) + sum(len(v) for v in extras.values())
    if len(plot) < 600 or total < config.PLATFORMS[platform]["min_source"]:
        if strict:
            raise InsufficientSource(f"Wikipedia article '{wt}' has too little factual text (plot {len(plot)} chars, total {total}) to write a truthful script")
        return None  # not enough factual source to write a truthful script
    return {**c, "wiki_title": wt, "wiki_url": "https://en.wikipedia.org/wiki/" + wt.replace(" ", "_"),
            "intro": intro, "plot": plot, "extras": extras, "views": pageviews(wt), "summary": (plot or intro)[:700].strip(),
            "sources": [c["catalog"], "Wikipedia", "Wikimedia Pageviews"]}


def category_order(platform, date=None):
    date = date or dt.date.today()
    i = config.PLATFORM_ORDER.index(platform)
    k = (date.toordinal() + i * 2) % len(config.CATEGORIES)
    return config.CATEGORIES[k:] + config.CATEGORIES[:k]


def pick(platform, taken_cats=(), taken_titles=(), date=None, log=print):
    used = used_titles() | {norm(t) for t in taken_titles}
    order = [c for c in category_order(platform, date) if c not in taken_cats] or category_order(platform, date)
    for cat in order:
        try:
            cands = candidates(cat)
        except Exception as e:
            log(f"[research] {cat} catalog failed: {e}")
            continue
        scored = []
        for c in cands:
            if not c["title"] or norm(c["title"]) in used:
                continue
            if c["country"] in INDIA_LANGS or c["country"] == "IN":
                continue
            scored.append(c)
        scored.sort(key=lambda x: -(x.get("popularity") or 0))
        for c in scored[:10]:
            try:
                v = verify(c, platform)
            except Exception as e:
                log(f"[research] verify error {c['title']}: {e}")
                continue
            if v:
                v["category"] = cat
                v["score"] = v["views"] + (c.get("popularity") or 0)
                return v
    raise RuntimeError(f"No verifiable title found for {platform}")


def pick_daily(date=None, log=print):
    picks, cats, titles = {}, [], []
    for p in config.PLATFORM_ORDER:
        r = pick(p, cats, titles, date, log)
        picks[p] = r
        cats.append(r["category"])
        titles.append(r["title"])
    return picks


class TitleError(RuntimeError):
    """A definite, user-facing verification outcome. ``status`` is what the UI shows; only SourceUnavailable is retryable."""
    status, retryable = "not_found", False


class SourceUnavailable(TitleError):
    status, retryable = "unavailable", True  # a catalog/Wikipedia call failed: we do NOT know whether the title exists


class AmbiguousTitle(TitleError):
    status = "ambiguous"


class IneligibleTitle(TitleError):
    status = "excluded"


class InsufficientSource(TitleError):
    status = "insufficient_sources"


ANIME_SERIES = {"TV", "TV_SHORT", "ONA", "OVA", "SPECIAL", "TV Special", "Special"}


def _year_of(v):
    try:
        return int(str(v)[:4])
    except (TypeError, ValueError):
        return None


def _pick_exact(title, year, items, what):
    """items: [(names, candidate)]. Exact (case/punctuation-insensitive) name or alias match, year-aware. Never guesses between several."""
    want = norm(title)
    hits = [c for names, c in items if want and want in {norm(n) for n in names if n}]
    if not hits:
        return None
    if year:
        same = [c for c in hits if c.get("year") == year]
        if not same:
            return None  # same name, different year: a different work (e.g. the 2023 live-action vs the 1999 anime); keep looking, never guess
        hits = same
    if len(hits) > 1:
        opts = ", ".join(f"{c.get('title')} ({c.get('year')}, {c.get('kind')})" for c in hits[:5])
        raise AmbiguousTitle(f"'{title}' matches several titles in {what}: {opts}. Add the year to choose one.")
    return hits[0]


def anilist_resolve(title, year=None):
    q = ("query($s:String){Page(perPage:15){media(type:ANIME,search:$s,isAdult:false){id title{romaji english native} synonyms startDate{year} "
         "countryOfOrigin format genres popularity siteUrl}}}")
    d = get("https://graphql.anilist.co", json_body={"query": q, "variables": {"s": title}})
    if not isinstance(d, dict) or (d.get("data") or {}).get("Page") is None:
        raise RuntimeError(f"AniList error: {str((d or {}).get('errors'))[:150]}")  # an API error is not 'no result'
    items = []
    for m in d["data"]["Page"]["media"] or []:
        t = m.get("title") or {}
        c = dict(title=t.get("english") or t.get("romaji"), alt=t.get("romaji"), year=(m.get("startDate") or {}).get("year"), country=m.get("countryOfOrigin"),
                 kind=m.get("format"), media_type="movie" if m.get("format") == "MOVIE" else "series", genres=m.get("genres") or [], popularity=m.get("popularity") or 0,
                 catalog="AniList", url=m.get("siteUrl"), hint="anime film" if m.get("format") == "MOVIE" else "anime",
                 category="Donghua" if m.get("countryOfOrigin") == "CN" else "Anime", aliases=[x for x in (m.get("synonyms") or [])][:8])
        items.append(([t.get("english"), t.get("romaji"), t.get("native"), *(m.get("synonyms") or [])], c))
    return _pick_exact(title, year, items, "AniList")


def jikan_resolve(title, year=None):
    d = get("https://api.jikan.moe/v4/anime", params={"q": title, "limit": 15, "sfw": "true"})
    if not isinstance(d, dict) or "data" not in d:
        raise RuntimeError("Jikan returned an unexpected response")
    items = []
    for m in d["data"]:
        names = [m.get("title"), m.get("title_english"), *(m.get("title_synonyms") or []), *[x.get("title") for x in (m.get("titles") or [])]]
        y = m.get("year") or ((((m.get("aired") or {}).get("prop") or {}).get("from") or {}).get("year"))
        typ = m.get("type")
        c = dict(title=m.get("title_english") or m.get("title"), alt=m.get("title"), year=y, country="JP", kind=typ, media_type="movie" if typ == "Movie" else "series",
                 genres=[g["name"] for g in m.get("genres", [])], popularity=m.get("members") or 0, catalog="Jikan/MyAnimeList", url=m.get("url"),
                 hint="anime film" if typ == "Movie" else "anime", category="Anime")
        items.append((names, c))
    return _pick_exact(title, year, items, "MyAnimeList")


def _tvmaze_resolve(title, year=None):
    """Exactly one exact-name match, or an error. /search/shows is used (singlesearch returns an arbitrary show when names collide)."""
    hits = [r["show"] for r in get("https://api.tvmaze.com/search/shows", params={"q": title}) if norm(r["show"].get("name")) == norm(title)]
    if not hits:
        return None
    if len(hits) > 1:
        if year:
            hits = [h for h in hits if _year_of(h.get("premiered")) == year]
        if len(hits) != 1:
            raise AmbiguousTitle(f"'{title}' matches {len(hits) or 'several'} different TV shows; add the year or use the exact catalog title (no guessing)")
    sh = hits[0]
    if (sh.get("language") or "").lower() in INDIA_NAMES:
        raise IneligibleTitle("India titles are not allowed")
    g, typ = sh.get("genres") or [], sh.get("type")
    c = _tvmaze_item(sh)
    if "Anime" in g:
        c["category"] = "Anime"
    elif typ == "Animation":
        c["category"] = "Cartoon"
    elif typ in ("Scripted", None):
        c["category"] = "Drama" if "Drama" in g else "TV Series"
    else:
        raise IneligibleTitle(f"'{title}' is a {typ} show; only scripted series, anime and cartoons are supported")
    c["media_type"] = "series"
    if year and c.get("year") != year:
        return None
    return c


def resolve_title(title, platform, log=print, year=None, category=None):
    """User-supplied title: infer category from catalogs, then verify against Wikipedia.

    Outcomes are explicit: a verified dict, or a TitleError (not_found / ambiguous / excluded / insufficient_sources) or SourceUnavailable (retryable).
    A catalog or network failure is NEVER reported as 'not found' and never marks anything verified."""
    year = _year_of(year)
    failures, c = [], None

    def attempt(name, fn):
        try:
            return fn()
        except TitleError:
            raise
        except Exception as e:  # noqa: BLE001 - timeouts, 429s, bad JSON: the title is simply unchecked at this catalog
            failures.append(name)
            log(f"[resolve] {name}: {e}")
            return None

    def tmdb_find():
        hits = []
        for r in tmdb("/search/multi", query=title)["results"]:
            if r.get("media_type") in ("movie", "tv") and norm(r.get("title") or r.get("name")) == norm(title):
                c = _tm(r, r["media_type"], "film" if r["media_type"] == "movie" else "TV series")
                c["media_type"] = "movie" if r["media_type"] == "movie" else "series"
                if 16 in c["genres"]:
                    c["category"] = "Cartoon"
                elif r["media_type"] == "movie":
                    c["category"] = "International Movies"
                else:  # live-action television goes to the series categories (TMDB genre 18 = Drama)
                    c["category"] = "Drama" if 18 in c["genres"] else "TV Series"
                hits.append(([c["title"], c.get("alt")], c))
        return _pick_exact(title, year, hits, "TMDB")

    steps = [("AniList", lambda: anilist_resolve(title, year)), ("MyAnimeList", lambda: jikan_resolve(title, year))]
    if config.TMDB_ENABLED:
        steps.append(("TMDB", tmdb_find))
    steps += [("TVmaze", lambda: _tvmaze_resolve(title, year)), ("Wikidata", lambda: wikidata_film(title))]
    for name, fn in steps:
        c = attempt(name, fn)
        if c and year and c.get("year") and c["year"] != year:
            c = None
        if c and failures and category and category != c.get("category") and not (category in ("Anime", "Cartoon") and c.get("category") in ("Anime", "Cartoon")):
            c = None  # a higher-priority catalog was unreachable: do not accept a lower-priority look-alike of another category
        if c:
            break
    if not c:
        if failures:
            raise SourceUnavailable(f"Could not reach {', '.join(dict.fromkeys(failures))} right now, so '{title}' could not be checked. This is temporary: try again in a minute.")
        raise TitleError(f"'{title}'{f' ({year})' if year else ''} was not found in AniList, MyAnimeList, TMDB, TVmaze or Wikidata (exact title or alias; no guessing)")
    if c["country"] in INDIA_LANGS or c["country"] == "IN":
        raise IneligibleTitle("India titles are not allowed")
    try:
        v = verify(c, platform, strict=True)
    except TitleError:
        raise
    except Exception as e:  # noqa: BLE001
        raise SourceUnavailable(f"Found '{c['title']}' in {c['catalog']}, but Wikipedia could not be reached to confirm it ({str(e)[:100]}). Try again shortly.")
    v["category"] = c["category"]
    v["score"] = v["views"]
    return v


def episodes(title):
    d = get("https://api.tvmaze.com/singlesearch/shows", params={"q": title, "embed": "episodes"})
    eps = d["_embedded"]["episodes"]
    seasons = {}
    for e in eps:
        seasons[e["season"]] = seasons.get(e["season"], 0) + 1
    return d["name"], seasons
