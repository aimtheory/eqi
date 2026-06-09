from eqi.service import CompanyService


class StubSecClient:
    def __init__(self, snapshots):
        self._snapshots = snapshots

    def cached_company_snapshots(self):
        return self._snapshots


def test_search_hq_countries_uses_cached_company_snapshots():
    service = CompanyService(
        StubSecClient(
            [
                {"ticker": "BABA", "hq_country": "China"},
                {"ticker": "TCEHY", "hq_country": "CN"},
                {"ticker": "CHILE", "hq_country": "Chile"},
            ]
        )
    )

    results = service.search_hq_countries(query="Ch", limit=10)

    assert results == [
        {"code": "CN", "name": "China", "count": 2},
        {"code": "CL", "name": "Chile", "count": 1},
        {"code": "TD", "name": "Chad", "count": 0},
    ]


def test_search_hq_countries_uses_internal_country_memory_without_cache():
    service = CompanyService(StubSecClient([]))

    results = service.search_hq_countries(query="Ch", limit=10)

    assert {country["name"] for country in results} == {"Chad", "Chile", "China"}
    assert all(country["count"] == 0 for country in results)


def test_search_hq_countries_matches_contains_after_prefixes():
    service = CompanyService(
        StubSecClient(
            [
                {"ticker": "US", "hq_country": "United States"},
                {"ticker": "GB", "hq_country": "United Kingdom"},
            ]
        )
    )

    results = service.search_hq_countries(query="King", limit=10)

    assert results == [{"code": "GB", "name": "United Kingdom", "count": 1}]


def test_search_hq_countries_counts_sec_state_codes_as_united_states():
    service = CompanyService(
        StubSecClient(
            [
                {"ticker": "AAPL", "hq_country": "CA"},
                {"ticker": "TSLA", "hq_country": "Texas"},
            ]
        )
    )

    results = service.search_hq_countries(query="United", limit=10)

    assert results[0] == {"code": "US", "name": "United States", "count": 2}
