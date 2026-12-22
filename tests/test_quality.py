"""Wrong-data guards: per-item match, shown-count cross-check, held runs, route confirmation, judge, golden."""

import uuid

import pytest

from carstat.core.models import AdapterResult, FetchRequest, FetchResult, JobStatus, Outcome, Route
from carstat.core.router import MemoryProfileStore, Router, SiteProfile
from carstat.discovery import site_search as ss
from carstat.discovery.query import Filters
from carstat.quality import golden, judge
from carstat.quality.checks import check, hold, shown_total

HOME = """<html><body><form id="site-search" action="/search/"><input type="text" name="q" placeholder="Search">
</form><p>Welcome</p></body></html>"""


def listing(titles, shown=""):
    rows = "".join(
        f'<div class="lot"><h3><a href="/item/{n}">{t}</a></h3><p>Price: $ {1000 + n}</p></div>'
        for n, t in enumerate(titles)
    )
    return f'<html><body><p class="count">{shown}</p><div class="list">{rows}</div></body></html>'


class ListSite:
    """HTTP rung serving pages through the real list extractor."""

    route = Route.HTTP

    def __init__(self, pages):
        self.pages, self.urls = pages, []

    def skip_reason(self, req, profile):
        return None if req.url else "needs a URL"

    async def run(self, req, profile):
        from carstat.extract.items import extract_items

        self.urls.append(req.url)
        body = self.pages.get(req.url)
        if body is None:
            return AdapterResult(outcome=Outcome.EMPTY, detail="not found", status_code=404, raw=b"nope")
        data = {"title": "t", "canonical": None, "json_ld": [], "items": extract_items(body, req.url)}
        return AdapterResult(outcome=Outcome.OK, data=data, raw=body.encode(), final_url=req.url, status_code=200)


class NoCatalog:
    route = Route.CATALOG

    def skip_reason(self, req, profile):
        return None if req.query else "no query"

    async def run(self, req, profile):
        return AdapterResult(outcome=Outcome.SKIPPED, detail="no callable op in catalog")


def site(pages, store=None):
    s = ListSite(pages)
    return Router([NoCatalog(), s], store or MemoryProfileStore()), s


def result(items, raw=b"", **meta):
    return FetchResult(status=JobStatus.DONE, route=Route.HTTP, attempts=[], data={"items": items}, raw=raw, meta=meta)


# ---- shown count -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Намерени \u0441\u0430 1 234 обяви", 1234),
        ("Showing 1-20 of 345 results", 345),
        ("57 Ergebnisse", 57),
        ("Results: 12", 12),
        ("Best lamps since 2024. Free delivery", None),
        ("2024 results", None),  # a year, not a count
        ("no count here", None),
    ],
)
def test_shown_total(text, want):
    assert shown_total(f"<html><body><div>{text}</div><script>var x = '99 results'</script></body></html>") == want


# ---- the checks ----------------------------------------------------------------------------------------


def test_wrong_page_is_held_not_narrowed():
    items = [{"title": f"Chair {i}", "price": "$ 10"} for i in range(5)]
    res, rep = check(result(items), Filters(words=["acme", "540"]), min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.NEEDS_REVIEW and not rep.ok
    assert "0 of 5 items match" in rep.reasons[0] and res.data["items"] == items  # kept for the reviewer


def test_misfits_are_dropped_when_most_match():
    items = [{"title": f"Acme 540 ({y})", "price": "$ 10"} for y in (2019, 2020, 2021, 2022)]
    items.append({"title": "Zenith 2020", "price": "$ 10"})
    f = Filters(words=["acme"], year_min=2020)
    res, rep = check(result(items), f, min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.DONE and rep.ok and rep.matched == 3
    assert [i["title"] for i in res.data["items"]] == ["Acme 540 (2020)", "Acme 540 (2021)", "Acme 540 (2022)"]
    assert "dropped 2 items" in res.meta["checks"]["notes"][0]


def test_words_on_a_browsed_category_path_count_as_matched():
    items = [{"title": f"540 model {i}"} for i in range(3)]
    res, _ = check(
        result(items, browsed_url="https://x.example/acme/"),
        Filters(words=["acme", "540"]),
        min_match_rate=0.6,
        count_tolerance=0.15,
    )
    assert res.status == JobStatus.DONE


def test_transliterated_words_on_a_browsed_path_count_as_matched():
    from carstat.discovery.site_search import translit

    word = "\u0430\u043a\u043c\u0435"  # Cyrillic for acme
    path = translit(word).lower()
    res, _ = check(
        result([{"title": "model 1"}, {"title": "model 2"}], browsed_url=f"https://x.example/{path}/"),
        Filters(words=[word]),
        min_match_rate=0.6,
        count_tolerance=0.15,
    )
    assert res.status == JobStatus.DONE


def test_count_mismatch_is_held_and_can_be_skipped():
    items = [{"title": f"Acme {i}"} for i in range(3)]
    raw = b"<html><body><p>Found 120 results</p></body></html>"
    res, rep = check(result(items, raw), Filters(words=["acme"]), min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.NEEDS_REVIEW and "shows 120 results but 3 were scraped" in rep.reasons[0]
    res, _ = check(result(items, raw), None, min_match_rate=0.6, count_tolerance=0.15, skip={"count"})
    assert res.status == JobStatus.DONE


def test_count_not_checked_when_pages_were_left_unread():
    items = [{"title": f"Acme {i}"} for i in range(20)]
    raw = b"<p>1 234 results</p>"
    res, _ = check(result(items, raw, pages_complete=False), None, min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.DONE
    res, _ = check(result(items, raw, total_pages=62), None, min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.DONE


def test_count_agreeing_passes_and_zero_results_with_items_is_held():
    items = [{"title": f"Acme {i}"} for i in range(19)]
    res, rep = check(result(items, b"<p>20 results</p>"), None, min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.DONE and rep.shown_total == 20
    res, rep = check(result(items, b"<p>0 results</p>"), None, min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.NEEDS_REVIEW and "says 0 results" in rep.reasons[0]


def test_hold_adds_reason():
    res = hold(result([]), "new route")
    assert res.status == JobStatus.NEEDS_REVIEW and res.meta["review"]["reasons"] == ["new route"]


# ---- through site search -------------------------------------------------------------------------------


async def test_search_returning_unrelated_items_is_held_and_its_route_not_saved():
    r, _ = site(
        {
            "https://shop.example/": HOME,
            "https://shop.example/search/?q=acme+540": listing([f"Garden chair {i}" for i in range(6)]),
        }
    )
    res, _ = await ss.fetch(r, FetchRequest(site="shop.example", query="acme 540"))
    assert res.status == JobStatus.NEEDS_REVIEW
    assert "0 of 6 items match" in res.meta["review"]["reasons"][0]
    assert res.meta["learned_route"] == {"search_url": "https://shop.example/search/?q={query}"}
    p = await r.profiles.get("shop.example")
    assert p is None or p.search_url is None  # never saved from a failed run


async def test_search_with_matching_items_saves_route_and_reports_key():
    r, _ = site(
        {
            "https://shop.example/": HOME,
            "https://shop.example/search/?q=acme+540": listing(
                [f"Acme 540 no {i}" for i in range(5)] + ["Zenith 1"], shown="6 results"
            ),
        }
    )
    res, _ = await ss.fetch(r, FetchRequest(site="shop.example", query="acme 540"))
    assert res.status == JobStatus.DONE and len(res.data["items"]) == 5
    assert res.meta["route_key"] == "search_url:https://shop.example/search/?q={query}"
    assert res.meta["checks"]["shown_total"] == 6
    assert (await r.profiles.get("shop.example")).search_url == "https://shop.example/search/?q={query}"


async def test_search_count_disagreeing_is_held():
    r, _ = site(
        {
            "https://shop.example/": HOME,
            "https://shop.example/search/?q=acme": listing([f"Acme {i}" for i in range(4)], shown="Намерени 250 обяви"),
        }
    )
    res, _ = await ss.fetch(r, FetchRequest(site="shop.example", query="acme"))
    assert res.status == JobStatus.NEEDS_REVIEW and "shows 250 results" in res.meta["review"]["reasons"][0]


async def test_plain_url_without_filters_is_not_checked():
    r, _ = site({"https://shop.example/list": listing(["Chair"] * 3, shown="99 results")})
    res, _ = await ss.fetch(r, FetchRequest(url="https://shop.example/list", max_pages=1))
    assert res.status == JobStatus.DONE


# ---- judge ---------------------------------------------------------------------------------------------


async def test_judge_off_by_default_and_errors_never_raise(monkeypatch):
    from carstat.config import Settings

    assert await judge.judge(b"<p>x</p>", "acme", Settings()) is None

    def boom(*a):
        raise RuntimeError("ollama down")

    monkeypatch.setattr(judge, "_run", boom)
    out = await judge.judge(b"<p>x</p>", "acme", Settings(llm_judge=True))
    assert out == {"error": "RuntimeError: ollama down"} and judge.disagrees(out) is None


async def test_judge_verdict_parsed(monkeypatch):
    from carstat.config import Settings

    monkeypatch.setattr(
        judge,
        "_run",
        lambda p, h, c: {"content": {"is_result_list": False, "matches_query": False, "why": "a home page"}},
    )
    out = await judge.judge(b"<p>x</p>", "acme", Settings(llm_judge=True, llm_judge_model="ollama/x"))
    assert out["is_result_list"] is False and out["model"] == "ollama/x"
    assert judge.disagrees(out) == "AI judge: not a result list for the query (a home page)"


def test_judge_config_local_and_api():
    from carstat.config import Settings

    assert judge._config(Settings())["llm"]["base_url"] == "http://localhost:11434"
    cfg = judge._config(Settings(llm_judge_model="openai/gpt-4o-mini", llm_judge_api_key="k"))
    assert cfg["llm"]["api_key"] == "k" and "base_url" not in cfg["llm"]


# ---- golden -------------------------------------------------------------------------------------------


def test_golden_record_and_evaluate(tmp_path):
    case = golden.GoldenCase(name="a", site="shop.example", query="acme")
    good = result([{"title": "Acme"}] * 10, route_key="search_url:x")
    rec = golden.record(case, good)
    assert rec.min_items == 5 and rec.route_key == "search_url:x"
    golden.save(tmp_path / "g.json", [rec])
    assert golden.load(tmp_path / "g.json") == [rec]
    assert golden.evaluate(rec, good)["ok"]
    few = result([{"title": "Acme"}] * 2, route_key="browse")
    out = golden.evaluate(rec, few)
    assert not out["ok"] and out["problems"] == [
        "2 items, expected at least 5",
        "route changed: search_url:x -> browse",
    ]
    with pytest.raises(ValueError, match="did not pass"):
        golden.record(case, hold(good, "new route"))


async def test_golden_run_case_against_a_site():
    r, _ = site(
        {
            "https://shop.example/": HOME,
            "https://shop.example/search/?q=acme": listing(["Garden chair"] * 4),
        }
    )
    out = await golden.run_case(r, golden.GoldenCase(name="a", site="shop.example", query="acme"))
    assert not out["ok"] and out["status"] == "needs_review"


# ---- Postgres: held jobs, approve / reject, route lock ---------------------------------------------------


async def test_new_site_route_is_held_then_approved_and_locked(sessions):
    from sqlalchemy import func, select

    from carstat.service import approve_job, run_job
    from carstat.storage.models import Record
    from carstat.storage.profiles import PgProfileStore

    pages = {
        "https://shop.example/": HOME,
        "https://shop.example/search/?q=acme": listing([f"Acme lamp {i}" for i in range(3)]),
    }
    r = Router([NoCatalog(), ListSite(pages)], PgProfileStore(sessions))
    req = FetchRequest(site="shop.example", query="acme")
    out = await run_job(req, r, sessions)
    assert out.result.status == JobStatus.NEEDS_REVIEW
    review = out.stats["review"]
    assert review["items"] == 3 and "approve its first result once" in review["reasons"][-1]
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Record)) == 0

    done = await approve_job(out.job_id, r.profiles, sessions)
    assert done["new"] == 3
    p = await r.profiles.get("shop.example")
    assert p.confirmed_routes == ["search_url:https://shop.example/search/?q={query}"]

    again = await run_job(req, r, sessions)  # confirmed route: stored straight away
    assert again.result.status == JobStatus.DONE and again.stats["unchanged"] == 3
    with pytest.raises(ValueError, match="not needs_review"):
        await approve_job(again.job_id, r.profiles, sessions)


async def test_failed_check_approved_saves_learned_route_and_skip(sessions):
    from carstat.service import approve_job, run_job
    from carstat.storage.profiles import PgProfileStore

    pages = {
        "https://shop.example/": HOME,
        "https://shop.example/search/?q=acme": listing([f"Acme {i}" for i in range(3)], shown="Намерени 40 обяви"),
    }
    r = Router([NoCatalog(), ListSite(pages)], PgProfileStore(sessions))
    out = await run_job(FetchRequest(site="shop.example", query="acme"), r, sessions)
    assert out.result.status == JobStatus.NEEDS_REVIEW
    assert out.stats["review"]["learned_route"] == {"search_url": "https://shop.example/search/?q={query}"}
    assert (await r.profiles.get("shop.example")).search_url is None
    await approve_job(out.job_id, r.profiles, sessions, skip_checks=["count"])
    p = await r.profiles.get("shop.example")
    assert p.search_url == "https://shop.example/search/?q={query}" and p.skip_checks == ["count"]
    again = await run_job(FetchRequest(site="shop.example", query="acme"), r, sessions)
    assert again.result.status == JobStatus.DONE


async def test_rejected_route_is_forgotten(sessions):
    from carstat.service import reject_job, run_job
    from carstat.storage.models import Job
    from carstat.storage.profiles import PgProfileStore

    pages = {
        "https://shop.example/": HOME,
        "https://shop.example/search/?q=acme": listing([f"Acme {i}" for i in range(3)]),
    }
    r = Router([NoCatalog(), ListSite(pages)], PgProfileStore(sessions))
    out = await run_job(FetchRequest(site="shop.example", query="acme"), r, sessions)
    assert (await r.profiles.get("shop.example")).search_url  # passed the checks: saved, not yet confirmed
    await reject_job(out.job_id, r.profiles, sessions)
    p = await r.profiles.get("shop.example")
    assert p.search_url is None and p.search_url_unusable and p.confirmed_routes == []
    async with sessions() as s:
        assert (await s.get(Job, uuid.UUID(out.job_id))).status == "rejected"


async def test_profile_store_keeps_confirmations():
    store = MemoryProfileStore()
    await store.put(SiteProfile(domain="a.example", confirmed_routes=["browse"], skip_checks=["count"]))
    p = await store.get("a.example")
    assert p.confirmed_routes == ["browse"] and p.skip_checks == ["count"]


def test_a_word_no_entry_spells_is_the_sites_own_abbreviation():
    items = [{"title": f"VW Golf VII 1.{n} TSI", "price": "$ 10"} for n in range(6)]
    items.append({"title": "VW Golf VII GTI", "text": "Volkswagen dealer, Golf GTI"})  # one dealer spells it out
    res, rep = check(result(items), Filters(words=["volkswagen", "golf"]), min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.DONE and rep.ok and rep.matched == 7
    assert any("volkswagen" in n for n in rep.notes)


def test_no_let_off_when_every_word_is_missing():
    items = [{"title": f"Chair {i}", "price": "$ 10"} for i in range(5)]
    res, _ = check(result(items), Filters(words=["volkswagen", "golf"]), min_match_rate=0.6, count_tolerance=0.15)
    assert res.status == JobStatus.NEEDS_REVIEW


def test_entries_from_another_section_are_dropped():
    items = [{"title": f"Acme 540 n{n}", "url": f"https://x.test/v/machines/acme-540-{n}"} for n in range(9)]
    items.append({"title": "Acme 540 spare belt", "url": "https://x.test/v/parts/acme-540-belt-1"})
    res, rep = check(result(items), Filters(words=["acme", "540"]), min_match_rate=0.6, count_tolerance=0.15)
    assert rep.ok and len(res.data["items"]) == 9 and "v/parts" in " ".join(rep.notes)


def test_slug_paths_are_not_sections():
    items = [{"title": f"Acme 540 n{n}", "url": f"https://x.test/detail/acme-540-{n}/A{n}x"} for n in range(9)]
    items.append({"title": "Acme 540 z", "url": "https://x.test/detail-top/acme-540-z/Az"})
    res, _ = check(result(items), Filters(words=["acme", "540"]), min_match_rate=0.6, count_tolerance=0.15)
    assert len(res.data["items"]) == 10
