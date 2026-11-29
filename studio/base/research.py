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


def wiki_lookup(c):
    """Identity check: page title must match the catalog title and mention the release year."""
    for name in filter(None, {c["title"], c.get("alt")}):
        hits = get(WIKI, params=dict(action="query", list="search", srsearch=f'{name} {c["hint"]}',
                                     srlimit=6, format="json"))["query"]["search"]
        for h in hits:
            if _base(h["title"]) != _base(name):
                continue
            d = get(WIKI, params=dict(action="query", prop="extracts", explaintext=1, redirects=1,
                                      exsectionformat="wiki", titles=h["title"], format="json"))
            page = next(iter(d["query"]["pages"].values()))
            text = page.get("extract", "")
            if c.get("year") and str(c["year"]) not in text[:4000]:
                continue  # ambiguous: do not guess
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


def verify(c, platform):
    wt, text = wiki_lookup(c)
    if not wt:
        return None
    intro, secs = split_sections(text)
    plot = "\n".join(v for k, v in secs.items() if k in PLOT_KEYS or k.startswith("plot"))
    extras = {k: v for k, v in secs.items() if k in EXTRA_KEYS and v}
    total = len(plot) + len(intro) + sum(len(v) for v in extras.values())
    if len(plot) < 600 or total < config.PLATFORMS[platform]["min_source"]:
        return None  # not enough factual source to write a truthful script
    return {**c, "wiki_title": wt, "wiki_url": "https://en.wikipedia.org/wiki/" + wt.replace(" ", "_"),
            "intro": intro, "plot": plot, "extras": extras, "views": pageviews(wt),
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


def _tvmaze_resolve(title, year=None):
    """Exactly one exact-name/year match, or an error. /search/shows avoids arbitrary collision selection."""
    hits = [r["show"] for r in get("https://api.tvmaze.com/search/shows", params={"q": title})
            if norm(r["show"].get("name")) == norm(title)
            and (year is None or _tvmaze_item(r["show"]).get("year") is not None and int(_tvmaze_item(r["show"])["year"]) == int(year))]
    if not hits:
        return None
    if len(hits) > 1:
        raise RuntimeError(f"'{title}' matches {len(hits)} different TV shows; add the year or use the exact catalog title (no guessing)")
    sh = hits[0]
    if (sh.get("language") or "").lower() in INDIA_NAMES:
        raise RuntimeError("India titles မလုပ်ရပါ")
    g, typ = sh.get("genres") or [], sh.get("type")
    c = _tvmaze_item(sh)
    if "Anime" in g:
        c["category"] = "Anime"
    elif typ == "Animation":
        c["category"] = "Cartoon"
    elif typ in ("Scripted", None):
        c["category"] = "Drama" if "Drama" in g else "TV Series"
    else:
        raise RuntimeError(f"'{title}' is a {typ} show; only scripted series, anime and cartoons are supported")
    return c


def resolve_title(title, platform, log=print, year=None, category=None):
    """Resolve an exact catalog title, optionally constrained by release year and requested category."""
    c = None
    requested_year = int(year) if str(year or "").isdigit() else None
    try:
        q = 'query($s:String){Page(perPage:5){media(type:ANIME,search:$s,isAdult:false){title{romaji english} startDate{year} countryOfOrigin format genres popularity siteUrl}}}'
        for m in get("https://graphql.anilist.co", json_body={"query": q, "variables": {"s": title}})["data"]["Page"]["media"]:
            names = [m["title"]["english"], m["title"]["romaji"]]
            media_year = (m.get("startDate") or {}).get("year")
            media_cat = "Donghua" if m.get("countryOfOrigin") == "CN" else "Anime"
            if (norm(title) in [norm(n) for n in names if n]
                    and (requested_year is None or media_year == requested_year)
                    and (not category or category not in ("Anime", "Donghua") or category == media_cat)):
                cat = media_cat
                c = dict(title=m["title"]["english"] or m["title"]["romaji"], alt=m["title"]["romaji"],
                         year=m["startDate"]["year"], country=m["countryOfOrigin"], kind=m["format"], genres=m["genres"],
                         popularity=m["popularity"], catalog="AniList", url=m["siteUrl"], hint="anime", category=cat)
                break
    except Exception as e:
        log(f"[resolve] anilist: {e}")
    if not c and config.TMDB_ENABLED:
        for r in tmdb("/search/multi", query=title)["results"]:
            if r.get("media_type") in ("movie", "tv") and norm(r.get("title") or r.get("name")) == norm(title):
                candidate = _tm(r, r["media_type"], "film" if r["media_type"] == "movie" else "TV series")
                if requested_year is not None and candidate.get("year") != requested_year:
                    continue
                if category and category not in ("Anime", "Donghua") and category != ("Cartoon" if 16 in candidate["genres"] else ("International Movies" if r["media_type"] == "movie" else ("Drama" if 18 in candidate["genres"] else "TV Series"))):
                    continue
                c = candidate
                if 16 in c["genres"]:
                    c["category"] = "Cartoon"
                elif r["media_type"] == "movie":
                    c["category"] = "International Movies"
                else:  # live-action television goes to the series categories (TMDB genre 18 = Drama)
                    c["category"] = "Drama" if 18 in c["genres"] else "TV Series"
                break
    if not c:  # free fallbacks without any API key: TVmaze (series), Wikidata (films)
        try:
            c = _tvmaze_resolve(title, requested_year)
        except RuntimeError:
            raise  # ambiguous / ineligible: never guess
        except Exception as e:
            log(f"[resolve] tvmaze: {e}")
    if not c:
        try:
            c = wikidata_film(title)
        except Exception as e:
            log(f"[resolve] wikidata: {e}")
    if not c:
        raise RuntimeError(f"'{title}' ကို catalog တွေမှာ တိတိကျကျ မတွေ့ပါ (ခန့်မှန်းမလုပ်ပါ)")
    if c["country"] in INDIA_LANGS or c["country"] == "IN":
        raise RuntimeError("India titles မလုပ်ရပါ")
    if requested_year is not None and (c.get("year") is None or int(c["year"]) != requested_year):
        raise RuntimeError(f"Catalog year mismatch: requested {requested_year}, found {c.get('year')}")
    if category and c.get("category") != category:
        raise RuntimeError(f"Category mismatch: requested {category}, catalog identifies {c.get('category')}")
    v = verify(c, platform)
    if not v:
        raise RuntimeError("Wikipedia source မလုံလောက်/ရှင်းလင်းမှုမရှိပါ")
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
