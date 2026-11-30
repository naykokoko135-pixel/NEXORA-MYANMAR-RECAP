"""Title verification: ONE PIECE (1999), aliases, years, ambiguity, outages, missing metadata. All network is faked (no live catalogs)."""
import unittest
from unittest import mock

from studio.base import research
from studio_tests.test_api import ApiBase

PLOT = " ".join(f"Monkey D. Luffy and his crew sail the Grand Line, meet new allies and fight enemies in episode arc {i}." for i in range(30))  # > 600 chars
ANIME_PAGE = ("One Piece is a Japanese anime television series produced by Toei Animation, based on the manga by Eiichiro Oda. It premiered on Fuji TV in October 1999.\n"
              "== Plot ==\n" + PLOT + "\n== Production ==\n" + "Toei Animation produced it. " * 300 + "\n== Reception ==\n" + "Critics praised it. " * 200)
MANGA_PAGE = ("One Piece is a Japanese manga series written and illustrated by Eiichiro Oda. It has been serialized since 1997 and has an anime adaptation that began in 1999.\n"
              "== Premise ==\n" + PLOT)
FILM_PAGE = "One Piece: Stampede is a 2019 Japanese animated film.\n== Plot ==\n" + PLOT + "\n== Production ==\n" + "Toei made the film. " * 300


def anilist(*media, errors=None):
    return {"data": None if errors else {"Page": {"media": list(media)}}, **({"errors": errors} if errors else {})}


def media(eng="ONE PIECE", romaji="ONE PIECE", year=1999, fmt="TV", country="JP", genres=("Action", "Adventure"), syn=("One Piece TV",), id=21):
    return {"id": id, "title": {"english": eng, "romaji": romaji, "native": "ワンピース"}, "synonyms": list(syn) if syn is not None else None, "startDate": {"year": year},
            "countryOfOrigin": country, "format": fmt, "genres": list(genres) if genres is not None else None, "popularity": 1, "siteUrl": f"https://anilist.co/anime/{id}"}


class Fake:
    """Routes the HTTP helper by URL. ``anilist_resp`` may be a dict or an Exception."""

    def __init__(self, anilist_resp=None, pages=None, tvmaze=None, wikidata=None, jikan=None, down=()):
        self.anilist_resp, self.pages, self.tvmaze, self.jikan, self.down = anilist_resp, pages or {}, tvmaze or [], jikan or {"data": []}, set(down)
        self.wikidata = wikidata or {"search": []}
        self.calls = []

    def __call__(self, url, params=None, headers=None, tries=3, timeout=30, json_body=None):
        self.calls.append(url)
        for host in self.down:
            if host in url:
                raise RuntimeError(f"HTTP failed {url}: timeout")
        if "graphql.anilist.co" in url:
            if isinstance(self.anilist_resp, Exception):
                raise self.anilist_resp
            return self.anilist_resp or anilist()
        if "api.jikan.moe" in url:
            return self.jikan
        if "api.tvmaze.com/search/shows" in url:
            return self.tvmaze
        if "wikidata.org" in url:
            return self.wikidata
        if "wikipedia.org" in url:
            if params.get("list") == "search":
                return {"query": {"search": [{"title": t} for t in self.pages]}}
            t = params["titles"]
            if t in self.pages:
                return {"query": {"pages": {"1": {"title": t, "extract": self.pages[t]}}}}
            return {"query": {"pages": {"-1": {"title": t, "missing": ""}}}}
        if "wikimedia.org" in url:
            return {"items": [{"views": 1000}] * 30}
        raise AssertionError("unexpected url " + url)


def run(fake, title="ONE PIECE", **kw):
    with mock.patch.object(research, "get", fake), mock.patch.object(research.config, "TMDB_ENABLED", False), mock.patch("time.sleep"):
        return research.resolve_title(title, kw.pop("platform", "youtube"), log=lambda *_: None, **kw)


GOOD_PAGES = {"One Piece": MANGA_PAGE, "One Piece (TV series)": ANIME_PAGE}


class OnePiece(unittest.TestCase):
    def test_one_piece_1999_is_a_verified_anime_series(self):
        v = run(Fake(anilist(media()), GOOD_PAGES), year=1999, category="Anime")
        self.assertEqual((v["category"], v["media_type"], v["kind"], v["country"], v["year"]), ("Anime", "series", "TV", "JP", 1999))
        self.assertEqual(v["wiki_url"], "https://en.wikipedia.org/wiki/One_Piece_(TV_series)")  # the anime article, not the manga that also mentions 1999
        self.assertIn("Action", v["genres"])
        self.assertTrue(v["summary"].startswith("Monkey D. Luffy"))
        self.assertEqual(v["sources"][0], "AniList")

    def test_case_insensitive_alias_and_year_matching(self):
        for t in ("one piece", "One   Piece", "ONE-PIECE", "one piece tv"):  # last one is an AniList synonym
            self.assertEqual(run(Fake(anilist(media()), GOOD_PAGES), title=t, year=1999)["title"], "ONE PIECE", t)

    def test_manga_page_alone_is_not_accepted_for_an_anime(self):
        with self.assertRaises(research.InsufficientSource):
            run(Fake(anilist(media()), {"One Piece": MANGA_PAGE}), year=1999)

    def test_movie_is_identified_as_a_movie_not_a_series(self):
        v = run(Fake(anilist(media(eng="One Piece: Stampede", romaji="One Piece: Stampede", year=2019, fmt="MOVIE", syn=[])), {"One Piece: Stampede (film)": FILM_PAGE}),
                title="One Piece: Stampede", year=2019)
        self.assertEqual(v["media_type"], "movie")


class Outcomes(unittest.TestCase):
    def test_ambiguous_exact_titles_need_a_year(self):
        two = anilist(media(year=1999), media(year=2023, id=22))
        with self.assertRaises(research.AmbiguousTitle) as cm:
            run(Fake(two, GOOD_PAGES))
        self.assertEqual(cm.exception.status, "ambiguous")
        self.assertEqual(run(Fake(two, GOOD_PAGES), year=1999)["year"], 1999)

    def test_year_mismatch_is_not_found_never_a_guess(self):
        with self.assertRaises(research.TitleError) as cm:
            run(Fake(anilist(media()), GOOD_PAGES), year=2005)
        self.assertEqual((cm.exception.status, cm.exception.retryable), ("not_found", False))

    def test_no_result_is_a_definite_not_found(self):
        with self.assertRaises(research.TitleError) as cm:
            run(Fake(anilist()), title="Zzzz Nonexistent Show")
        self.assertEqual((cm.exception.status, cm.exception.retryable), ("not_found", False))

    def test_similar_but_not_exact_title_is_not_matched(self):
        with self.assertRaises(research.TitleError) as cm:
            run(Fake(anilist(media(eng="One Piece Film: Red", romaji="One Piece Film: Red", year=2022, fmt="MOVIE", syn=[])), GOOD_PAGES), year=None)
        self.assertEqual(cm.exception.status, "not_found")

    def test_timeouts_everywhere_are_retryable_unavailable_not_not_found(self):
        f = Fake(down=("anilist", "jikan", "tvmaze", "wikidata"))
        with self.assertRaises(research.SourceUnavailable) as cm:
            run(f, year=1999, category="Anime")
        self.assertEqual((cm.exception.status, cm.exception.retryable), ("unavailable", True))

    def test_graphql_error_body_and_rate_limit_are_outages(self):
        for resp in (anilist(errors=[{"message": "Too Many Requests"}]), RuntimeError("HTTP failed: 429")):
            fake = Fake(resp, down=("jikan", "tvmaze", "wikidata")) if not isinstance(resp, dict) else Fake(resp, down=("jikan", "tvmaze", "wikidata"))
            with self.assertRaises(research.SourceUnavailable):
                run(fake, year=1999)

    def test_anilist_down_still_resolves_via_myanimelist_but_a_lookalike_series_is_refused(self):
        jikan = {"data": [{"title": "One Piece", "title_english": None, "title_synonyms": [], "titles": [], "year": 1999, "type": "TV", "genres": [{"name": "Action"}], "members": 5, "url": "https://myanimelist.net/anime/21"}]}
        v = run(Fake(RuntimeError("timeout"), GOOD_PAGES, jikan=jikan), year=1999, category="Anime")
        self.assertEqual((v["catalog"], v["media_type"]), ("Jikan/MyAnimeList", "series"))
        live = [{"show": {"id": 9, "name": "One Piece", "type": "Scripted", "language": "English", "genres": ["Action"], "premiered": "2023-08-31", "network": None, "webChannel": {"country": {"code": "US"}}}}]
        with self.assertRaises(research.SourceUnavailable):  # AniList+MAL down: the 2023 live-action must not stand in for the 1999 anime
            run(Fake(RuntimeError("t"), GOOD_PAGES, tvmaze=live, down=("jikan",)), category="Anime")

    def test_wikipedia_outage_after_catalog_match_is_retryable_not_verified(self):
        with self.assertRaises(research.SourceUnavailable):
            run(Fake(anilist(media()), GOOD_PAGES, down=("wikipedia",)), year=1999)

    def test_missing_catalog_metadata_does_not_crash_and_is_reported_honestly(self):
        v = run(Fake(anilist(media(genres=None, syn=None)), GOOD_PAGES), year=1999)
        self.assertEqual(v["genres"], [])
        thin = {"One Piece (TV series)": "One Piece is a Japanese anime television series from 1999.\n== Plot ==\nShort."}
        with self.assertRaises(research.InsufficientSource) as cm:
            run(Fake(anilist(media()), thin), year=1999)
        self.assertEqual(cm.exception.status, "insufficient_sources")


class VerifyEndpoint(ApiBase):
    async def verify(self, fake, **body):
        with mock.patch.object(research, "get", fake), mock.patch.object(research.config, "TMDB_ENABLED", False), mock.patch("time.sleep"):
            r = await self.post("/api/research/verify", json={"title": "ONE PIECE", "platform": "youtube", **body})
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_verified_one_piece_returns_sources_and_a_usable_source_id(self):
        await self.login()
        d = await self.verify(Fake(anilist(media()), GOOD_PAGES), year=1999, category="Anime")
        self.assertTrue(d["verified"], d)
        self.assertEqual((d["status"], d["media_type"], d["country"]), ("verified", "series", "JP"))
        self.assertTrue(d["source_id"] and d["summary"] and {s["name"] for s in d["sources"]} >= {"AniList", "Wikipedia"})

    async def test_outage_is_retryable_unavailable_and_never_verified(self):
        await self.login()
        d = await self.verify(Fake(down=("anilist", "jikan", "tvmaze", "wikidata")), year=1999, category="Anime")
        self.assertEqual((d["verified"], d["status"], d["retryable"], d["source_id"]), (False, "unavailable", True, ""))

    async def test_no_result_and_ambiguous_have_their_own_statuses(self):
        await self.login()
        self.assertEqual((await self.verify(Fake(anilist()), title="Nope Nope"))["status"], "not_found")
        d = await self.verify(Fake(anilist(media(year=1999), media(year=2023, id=2))), category="Anime")
        self.assertEqual((d["status"], d["verified"], d["retryable"]), ("ambiguous", False, False))

    async def test_forged_or_expired_source_id_is_rejected(self):
        await self.login()
        r = await self.post("/api/projects", json={"title": "ONE PIECE", "platform": "youtube", "category": "Anime", "autostart": True, "source_id": "forged", "config": {}})
        self.assertEqual(r.status, 400)

    async def test_unverified_title_never_gets_a_source_id(self):
        await self.login()
        d = await self.verify(Fake(anilist(media()), {"One Piece": MANGA_PAGE}), year=1999, category="Anime")
        self.assertEqual((d["verified"], d["status"], d["source_id"]), (False, "insufficient_sources", ""))


if __name__ == "__main__":
    unittest.main()
