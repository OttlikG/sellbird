"""The Companies place by search: each discovery run lists the companies it
found, newest search first, under a name you can give it."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import sellbird.config as sellbird_config
import sellbird.dashboard as dash
from sellbird.collectors import discover as D
from sellbird.collectors.discover import Business, DiscoveryProvider, DiscoveryQuery, search_params
from sellbird.signals import seed_signal_catalog
from sellbird.state import MIGRATIONS, StateManager

ORIGIN = "http://127.0.0.1:5555"
CONFIG = SimpleNamespace(
    icp=SimpleNamespace(industries=["forging company"], titles=["Managing Director"],
                        hiring_signals=["fejlesztő"], geography=[], geo_coordinates={}),
    compliance=SimpleNamespace(do_not_contact=[]),
    product=SimpleNamespace(name="P"),
)


class _Finds(DiscoveryProvider):
    """A search that returns the same few sites for any query."""
    key, label, kind = "fake", "Fake search", "serp"

    def __init__(self, *domains):
        self.domains = domains

    def configured(self, env):
        return True

    def estimate(self, queries):
        return 0.0

    async def fetch(self, client, env, query):
        return [Business(name=d.split(".")[0].title(), domain=d, website=f"https://{d}",
                         provider="fake") for d in self.domains]


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "sellbird.db"
    monkeypatch.setattr(dash, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "PID_FILE", tmp_path / "data" / "sellbird.pid")
    monkeypatch.setattr(dash, "LOG_FILE", tmp_path / "data" / "sellbird.log")
    monkeypatch.setattr(sellbird_config, "load_config", lambda *a, **k: CONFIG)
    monkeypatch.setattr("sellbird.config.load_env", lambda: SimpleNamespace(model_dump=lambda: {}),
                        raising=False)
    dash.token_store.configure(tmp_path / "data" / "dashboard-token")
    state = StateManager(db_path=str(db))

    async def _init():
        await state.init_db()
        await seed_signal_catalog(state)
    asyncio.run(_init())
    return {"token": dash.token_store.get(), "state": state, "db": db}


@pytest.fixture
def client(env):
    with TestClient(dash.app, base_url=ORIGIN,
                    headers={"Authorization": f"Bearer {env['token']}"}) as c:
        yield c


def _search(env, monkeypatch, domains, name="", confirm=("FOUND_IN_SERP",)):
    monkeypatch.setitem(D.PROVIDERS, "fake", _Finds(*domains))

    async def go():
        for code in confirm:
            await env["state"].set_signal_status(code, "confirmed")
        queries = D.build_queries(CONFIG, preset="hiring_hu")[:1]
        return await D.run_discovery(env["state"], CONFIG, "fake", queries, name=name)
    return asyncio.run(go())


def test_each_search_lists_what_it_found_newest_first(env, client, monkeypatch):
    first = _search(env, monkeypatch, ["alpha.example", "beta.example"])
    second = _search(env, monkeypatch, ["beta.example", "gamma.example"], name="  Dev hiring,   Hungary ")
    assert (first.new_companies, second.new_companies, second.known_companies) == (2, 1, 1)

    groups = client.get("/api/companies/searches").json()["groups"]
    assert [g["id"] for g in groups] == [second.run_id, first.run_id]
    newest, older = groups
    assert newest["title"] == "Dev hiring, Hungary" and newest["name"] == "Dev hiring, Hungary"
    assert newest["auto_title"] == "Hungarian companies hiring for your roles"
    assert newest["provider"] == "Fake search"
    assert (newest["new"], newest["known"]) == (1, 1)
    assert (older["title"], older["new"], older["known"]) == (
        "Hungarian companies hiring for your roles", 2, 0)

    ids = {c["domain"]: c["id"] for c in client.get("/api/companies").json()}
    # A company two searches found is in both, marked found earlier in the later one.
    assert {m["id"]: m["is_new"] for m in newest["companies"]} == {
        ids["beta.example"]: False, ids["gamma.example"]: True}
    assert {m["id"] for m in older["companies"]} == {ids["alpha.example"], ids["beta.example"]}


def test_a_search_knows_its_companies_even_with_no_signal_recorded(env, client, monkeypatch):
    # Only signals this search never produces are confirmed: it records no
    # observation, and still lists what it found.
    report = _search(env, monkeypatch, ["alpha.example"], confirm=("REVIEW_RATING",))
    assert report.observations == 0 and report.new_companies == 1
    [group] = client.get("/api/companies/searches").json()["groups"]
    assert group["id"] == report.run_id and len(group["companies"]) == 1


def test_a_search_with_nothing_found_is_still_listed(env, client, monkeypatch):
    report = _search(env, monkeypatch, [])
    [group] = client.get("/api/companies/searches").json()["groups"]
    assert group["id"] == report.run_id and group["companies"] == [] and group["new"] == 0


def test_you_can_name_and_rename_a_search(env, client, monkeypatch):
    report = _search(env, monkeypatch, ["alpha.example"])
    url = f"/api/companies/searches/{report.run_id}/name"
    assert client.post(url, json={"name": "Dev hiring, Hungary"}).json()["success"]
    [group] = client.get("/api/companies/searches").json()["groups"]
    assert group["title"] == "Dev hiring, Hungary"
    # An empty name goes back to Sellbird's own.
    assert client.post(url, json={"name": ""}).json()["message"] == "Back to its own name."
    [group] = client.get("/api/companies/searches").json()["groups"]
    assert group["title"] == group["auto_title"] and group["name"] == ""
    assert client.post("/api/companies/searches/nope/name", json={"name": "x"}).status_code == 404


def test_companies_no_search_found_are_grouped_by_where_they_came_from(env, client, monkeypatch):
    _search(env, monkeypatch, ["alpha.example"])
    with sqlite3.connect(env["db"]) as c:
        c.executemany("INSERT INTO companies (id, name, domain, source) VALUES (?, ?, ?, ?)",
                      [("w1", "Web One", "webone.example", "web_search"),
                       ("i1", "Listed", "listed.example", "import")])
    groups = client.get("/api/companies/searches").json()["groups"]
    assert groups[0]["kind"] == "search"
    rest = {g["kind"]: g for g in groups[1:]}
    assert rest["prospecting"]["title"] == "Found while prospecting"
    assert [m["id"] for m in rest["prospecting"]["companies"]] == ["w1"]
    assert [m["id"] for m in rest["import"]["companies"]] == ["i1"]


def test_your_agent_may_read_the_searches_but_not_rename_one():
    from sellbird import agent_policy
    assert agent_policy.agent_may("GET", "/api/companies/searches")
    assert not agent_policy.agent_may("POST", "/api/companies/searches/abc123/name")


def test_earlier_searches_are_filled_in_from_what_they_recorded(tmp_path):
    db = tmp_path / "sellbird.db"
    state = StateManager(db_path=str(db))
    asyncio.run(state.init_db())
    asyncio.run(seed_signal_catalog(state))
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO runs (id, stage, provider, started_at) "
                  "VALUES ('r1', 'discover', 'serper', '2026-01-02 10:00:00')")
        c.execute("INSERT INTO runs (id, stage, provider, started_at) "
                  "VALUES ('p1', 'profile', 'http', '2026-01-02 11:00:00')")
        c.executemany("INSERT INTO companies (id, domain, created_at) VALUES (?, ?, ?)",
                      [("old", "old.example", "2026-01-01 09:00:00"),
                       ("new", "new.example", "2026-01-02 10:00:05")])
        c.executemany("INSERT INTO observations (id, company_id, signal_code, run_id) VALUES (?, ?, ?, ?)",
                      [("o1", "old", "FOUND_IN_SERP", "r1"), ("o2", "new", "FOUND_IN_SERP", "r1"),
                       ("o3", "new", "FOUND_IN_SERP", "r1"), ("o4", "old", "FOUND_IN_SERP", "p1")])
        c.execute("DELETE FROM run_companies")
        c.execute(f"PRAGMA user_version = {len(MIGRATIONS) - 1}")
    asyncio.run(state.init_db())
    with sqlite3.connect(db) as c:
        rows = sorted(c.execute("SELECT run_id, company_id, is_new FROM run_companies").fetchall())
    # A profiling run is not a search; a company already known was found earlier.
    assert rows == [("r1", "new", 1), ("r1", "old", 0)]


def test_a_search_describes_what_it_looked_for():
    preset = search_params(D.build_queries(CONFIG, preset="hiring_hu"), name=" Dev  hiring ")
    assert preset == {"name": "Dev hiring", "preset": "hiring_hu",
                      "label": "Hungarian companies hiring for your roles", "terms": [], "places": []}
    icp = search_params([DiscoveryQuery(term="dentist", location="Szeged, Hungary"),
                         DiscoveryQuery(term="fogászat", location="Szeged, Hungary")])
    assert icp["label"] == "Your ICP's industries" and icp["preset"] == ""
    assert icp["terms"] == ["dentist", "fogászat"] and icp["places"] == ["Szeged, Hungary"]
