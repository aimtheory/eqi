from fastapi.testclient import TestClient

from eqi.main import create_app, get_company_service


class StubService:
    def get_company(self, ticker: str):
        if ticker.upper() != "AAPL":
            return None
        return {
            "cik": "0000320193",
            "name": "Apple Inc.",
            "ticker": "AAPL",
            "hq_country": "United States",
            "shares_outstanding": 1000,
            "shares_authorized": 2000,
            "as_of_date": "2024-12-31",
            "tag_used_outstanding": "dei:EntityCommonStockSharesOutstanding",
            "tag_used_authorized": "us-gaap:CommonStockSharesAuthorized",
            "filed_at_outstanding": "2025-01-31",
            "filed_at_authorized": "2025-01-31",
            "source": {
                "submissions": "https://data.sec.gov/submissions/CIK0000320193.json",
                "companyfacts": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json",
            },
        }

    def search(self, query: str, limit: int, offset: int):
        return [
            {"ticker": "AAPL", "name": "Apple Inc.", "cik": "0000320193"},
            {"ticker": "MSFT", "name": "Microsoft Corp.", "cik": "0000789019"},
        ][offset : offset + limit]


def test_get_company_returns_snapshot():
    app = create_app()
    app.dependency_overrides[get_company_service] = lambda: StubService()
    client = TestClient(app)
    response = client.get("/api/v1/companies/AAPL")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ticker"] == "AAPL"
    assert payload["shares_outstanding"] == 1000


def test_get_company_missing():
    app = create_app()
    app.dependency_overrides[get_company_service] = lambda: StubService()
    client = TestClient(app)
    response = client.get("/api/v1/companies/ZZZZ")
    assert response.status_code == 404


def test_search_companies():
    app = create_app()
    app.dependency_overrides[get_company_service] = lambda: StubService()
    client = TestClient(app)
    response = client.get("/api/v1/companies?query=app")
    assert response.status_code == 200
    payload = response.json()
    assert payload["query"] == "app"
    assert len(payload["results"]) == 2


def test_status_allows_quantifai_dashboard_cors():
    app = create_app()
    client = TestClient(app)

    response = client.options(
        "/api/v1/status",
        headers={
            "Origin": "https://staging.quantifai.aimtheory.com",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://staging.quantifai.aimtheory.com"
