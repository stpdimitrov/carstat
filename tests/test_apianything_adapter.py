from carstat.adapters.apianything.adapters import CatalogAdapter, LearnAdapter
from carstat.adapters.apianything.client import ApiAnythingUnavailable
from carstat.core.models import FetchRequest, LearnSpec, Outcome

FOUND = {
    "matches": [
        {
            "site": "iaai",
            "domain": "iaai.com",
            "matched": ["lots"],
            "operations": [
                {"name": "searchVehicles", "matched": ["lots"], "params": [{"name": "q", "required": True}]}
            ],
        }
    ]
}


class FakeAA:
    def __init__(self, call_result=None, unavailable=False):
        self.calls = []
        self.call_result = call_result or {"ok": True, "tier": 1, "data": [{"title": "2012 BMW 550I"}]}
        self.unavailable = unavailable

    async def find(self, q):
        if self.unavailable:
            raise ApiAnythingUnavailable("no node")
        self.calls.append(("find", q))
        return FOUND

    async def call(self, site, op, args=None):
        self.calls.append(("call", site, op, args))
        return self.call_result

    async def learn(self, **kw):
        self.calls.append(("learn", kw))
        return {"ok": True, "site": "ex", "op": "search", "data": [{"a": 1}]}


async def test_catalog_free_text():
    aa = FakeAA()
    res = await CatalogAdapter(aa).run(FetchRequest(query="BMW 550 lots"), None)
    assert res.outcome == Outcome.OK
    assert ("call", "iaai", "searchVehicles", {"q": "BMW 550"}) in aa.calls
    assert res.meta["apianything"] == {"site": "iaai", "op": "searchVehicles"}


async def test_catalog_empty_rows_is_empty():
    aa = FakeAA({"ok": True, "data": {"columns": ["a"], "rows": []}})
    res = await CatalogAdapter(aa).run(FetchRequest(query="zzz lots"), None)
    assert res.outcome == Outcome.EMPTY


async def test_catalog_failure_class_is_failed_not_blocked():
    aa = FakeAA({"ok": False, "class": "blocked", "reason": "403"})
    res = await CatalogAdapter(aa).run(FetchRequest(query="x lots"), None)
    assert res.outcome == Outcome.FAILED  # Scrapling rungs decide on stealth, not api-anything


async def test_catalog_unavailable_is_skipped():
    res = await CatalogAdapter(FakeAA(unavailable=True)).run(FetchRequest(url="https://a.com"), None)
    assert res.outcome == Outcome.SKIPPED


async def test_learn_needs_spec_then_runs():
    ad = LearnAdapter(FakeAA())
    assert ad.skip_reason(FetchRequest(url="https://ex.com"), None)
    spec = LearnSpec(trigger="https://ex.com/s?q={q}", args={"q": "a"}, args2={"q": "b"}, args3={"q": "c"})
    req = FetchRequest(url="https://ex.com/s?q=a", learn=spec)
    assert ad.skip_reason(req, None) is None
    res = await ad.run(req, None)
    assert res.outcome == Outcome.OK and res.meta["apianything"] == {"site": "ex", "op": "search"}
