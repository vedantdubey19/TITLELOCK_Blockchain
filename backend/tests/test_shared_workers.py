"""Independent, long-lived ASGI processes sharing only the test database."""
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.test_auth_postgres import postgres_auth
from tests.test_sales import sales


def initialize(url):
    global client
    client = TestClient(create_app(Settings(_env_file=None, app_env="testing",
        secret_key="test-secret-key", sale_token_secret="independent-test-sale-secret",
        database_url=url, chain_mode="mock")))


def request(token, method, path, data, expected):
    response = client.request(method, path, json=data, headers={"Authorization": "Bearer " + token})
    assert response.status_code == expected, response.text
    return response.json() if response.content else None


def worker(repo):
    return ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn"),
                               initializer=initialize, initargs=(repo.database_url,))


def test_shared_sessions_parcels_and_durable_assessment(sales):
    repo, accounts, _, _ = sales
    token = accounts["registrar"]["access_token"]
    data = dict(parcel_id="LAND-1", buyer_username="buyer", document_hash="worker-test-document")

    def call(process, method, path, body=None, status=200):
        return process.submit(request, token, method, path, body, status).result(timeout=30)

    with worker(repo) as first, worker(repo) as second:
        for process in (first, second):
            call(process, "GET", "/api/auth/me")
        path = "/api/risk/assessments"
        assert call(first, "POST", path, data, 201)["decision"] == "CLEAR"
        with repo.connect() as conn:
            conn.execute("UPDATE parcels SET frozen=true WHERE ulpin='LAND-1'")
        for process in (second, first):
            assert call(process, "POST", path, data, 201)["decision"] == "BLOCK"
        with repo.connect() as conn:
            conn.execute("UPDATE parcels SET frozen=false WHERE ulpin='LAND-1'")
        assessment = call(second, "POST", path, data, 201)
        assert assessment["decision"] == "CLEAR"

    with worker(repo) as restarted, worker(repo) as peer:
        call(restarted, "POST", "/api/sales", data | {"assessment_id": assessment["id"]}, 201)
        call(peer, "GET", "/api/auth/me")
        call(restarted, "POST", "/api/auth/logout", status=204)
        call(peer, "GET", "/api/auth/me", status=401)


def test_concurrent_bootstrap_and_missing_storage(postgres_auth):
    import psycopg
    import pytest
    from concurrent.futures import ThreadPoolExecutor
    from app.migrations import run_migrations

    _, repo = postgres_auth
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run_migrations, [repo.database_url] * 2))
    with repo.connect() as conn:
        assert conn.execute("SELECT count(*) FROM parcels").fetchone()["count"] > 0
        assert not conn.execute("""SELECT parcel_id FROM ownerships
            GROUP BY parcel_id, user_id HAVING count(*) > 1""").fetchall()
        conn.execute("ALTER TABLE auth_sessions RENAME COLUMN token_hash TO missing_token")
    with pytest.raises(psycopg.errors.UndefinedColumn):
        run_migrations(repo.database_url)
