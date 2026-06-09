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
    ]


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
