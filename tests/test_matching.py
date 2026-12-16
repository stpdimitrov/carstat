from carstat.adapters.apianything.matching import candidates, residual_query

IAAI = {
    "matches": [
        {
            "site": "iaai",
            "domain": "iaai.com",
            "matched": ["auction", "lots"],
            "operations": [
                {
                    "name": "searchVehicles",
                    "matched": ["auction", "lots"],
                    "params": [{"name": "q", "type": "string", "required": True}],
                }
            ],
        },
        {
            "site": "openstreetmap",
            "domain": "openstreetmap.org",
            "matched": ["car"],
            "operations": [
                {
                    "name": "reverseGeocode",
                    "matched": [],
                    "params": [
                        {"name": "lat", "type": "string", "required": True},
                        {"name": "lon", "type": "string", "required": True},
                    ],
                }
            ],
        },
    ]
}


def test_residual_query():
    assert residual_query("BMW 550 lots", ["lots"]) == "BMW 550"
    assert residual_query("lots", ["lots"]) == "lots"


def test_free_text_query_picks_search_op_with_residual():
    c = candidates(IAAI, query="BMW 550 lots", domain=None, url=None)
    assert c[0].site == "iaai"
    assert c[0].op == "searchVehicles"
    assert c[0].args == {"q": "BMW 550"}
    assert all(x.site != "openstreetmap" for x in c)


def test_domain_filter():
    assert candidates(IAAI, query="camry", domain="copart.com", url=None) == []
    assert candidates(IAAI, query="camry", domain="iaai.com", url=None)[0].args == {"q": "camry"}
    assert candidates(IAAI, query="camry", domain="iaai", url=None)  # api-anything site name works too


def test_bare_url_does_not_guess_args():
    assert candidates(IAAI, query=None, domain="iaai.com", url="https://www.iaai.com/x") == []


def test_url_op_takes_url():
    found = {
        "matches": [
            {
                "site": "x",
                "domain": "x.com",
                "operations": [{"name": "page", "params": [{"name": "url", "required": True}]}],
            }
        ]
    }
    c = candidates(found, query=None, domain="x.com", url="https://x.com/a")
    assert c[0].args == {"url": "https://x.com/a"}
