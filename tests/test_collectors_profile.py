"""Tests for the free PROFILE collector and the observation model."""

import os
from contextlib import closing
import tempfile

import pytest
import pytest_asyncio

from sellbird.collectors.profile import (
    ProfileCollector, books_in_hungarian, title_looks_like_role, _strip_code,
)
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.signals import SIGNAL_CATALOG, seed_signal_catalog
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmp:
        sm = StateManager(os.path.join(tmp, "t.db"))
        await sm.init_db()
        yield sm


def collector(confirmed=None):
    c = ProfileCollector.__new__(ProfileCollector)
    c.confirmed = confirmed or set()
    c.site_names = {}
    return c


# ── agency detection (the highest-value signal) ──

def test_agency_detected_from_strong_credit():
    html = """<footer><p>© 2026 Acme Roofing.
      Powered by <a href="https://rcmdigital.com">RCM Digital</a></p></footer>"""
    got = collector().detect_agency(html, "acmeroofing.com")
    assert got is not None
    name, conf, url = got
    assert "RCM" in name and conf == 0.9 and "rcmdigital" in url


def test_agency_descriptive_anchor_scores_lower_but_records():
    html = """<footer><a href="https://xyz.com">Roofing Website Design and Marketing</a></footer>"""
    got = collector().detect_agency(html, "acme.com")
    assert got is not None and got[1] == 0.75


def test_bare_link_is_not_recorded():
    """A bare footer link is usually the business's own second brand."""
    html = """<footer><a href="https://someplace.com">Someplace</a></footer>"""
    assert collector().detect_agency(html, "acme.com") is None


def test_benign_footer_links_ignored():
    html = """<footer>
      <a href="https://facebook.com/acme">Facebook</a>
      <a href="https://g.page/acme">Google</a>
      <a href="https://gaf.com">GAF Certified</a>
      <a href="https://accessibe.com">Accessibility</a>
    </footer>"""
    assert collector().detect_agency(html, "acme.com") is None


def test_self_links_ignored():
    html = """<footer>Powered by <a href="https://acme.com/about">Acme</a></footer>"""
    assert collector().detect_agency(html, "acme.com") is None


# ── people: real names vs page titles ──

def test_real_people_extracted_with_titles():
    html = """<div><h3>Michael Torres</h3><p>Owner &amp; President</p>
               <h3>Sarah Chen</h3><p>Operations Manager</p>
               <h3>Dave Kowalski</h3><p>Lead Estimator</p></div>"""
    people = collector().detect_people(html)
    assert len(people) == 3, "trailing context must not consume later matches"
    assert people[0]["title"] == "Owner & President"   # entities decoded, no bleed
    assert people[1]["title"] == "Operations Manager"
    assert people[0]["is_decision_maker"] is True
    assert people[2]["is_decision_maker"] is False


def test_page_titles_are_not_people():
    """The classic failure: nav headings that look like Firstname Lastname."""
    html = """<ul><li><h3>Request Service</h3><p>Get a free estimate</p></li>
                  <li><h3>Baker History</h3><p>Founded in 1915</p></li>
                  <li><h3>Commercial Services</h3><p>Roof repair</p></li></ul>"""
    assert collector().detect_people(html) == []


def test_feature_lists_are_not_people():
    """Bold lead-ins on a services page: "<strong>HOA Boards</strong> — ..."."""
    html = """<ul><li><strong>HOA Boards</strong> — Desiring consistent oversight and
                  a trusted management partner dedicated to accountability.</li>
              <li><strong>Scope Alignment</strong> — Service levels are defined
                  clearly before engagement begins.</li>
              <li><strong>Process-Driven Consistency</strong> — Structured workflows
                  for every community.</li></ul>"""
    assert collector().detect_people(html) == []


def test_lowercase_nav_heading_is_not_a_name():
    html = """<strong class="nav">Customer care</strong>
              <div>Responsive Customer Service. 24/7/365 Availability.</div>"""
    assert collector().detect_people(html) == []


def test_title_stops_at_the_block_and_never_carries_html():
    """The 220-char window used to end mid-tag: 'CEO <div class="descriptio'."""
    bio = "Peter Lindqvist joined Acme in 2005 and serves as CEO, bringing experience. " * 4
    html = (f'<div><h3>Peter Lindqvist</h3>\n<p>CEO</p>\n<p class="description">{bio}</p>'
            '<h3>Rosa Delgado</h3><p>President</p></div>')
    people = collector().detect_people(html)
    assert [(p["first_name"], p["title"]) for p in people] == [
        ("Peter", "CEO"), ("Rosa", "President")]
    assert all(p["is_decision_maker"] for p in people)


def test_name_in_link_with_title_after_br():
    html = ('<p><a href="/nora-bexley/"><strong>Nora Bexley</strong></a>'
            '<br />Chief Executive Officer</p>')
    [person] = collector().detect_people(html)
    assert person["title"] == "Chief Executive Officer"
    assert person["is_decision_maker"] is True


def test_title_role_gate():
    assert title_looks_like_role("Owner and founder of the company")
    assert title_looks_like_role("Operations Manager")
    assert not title_looks_like_role("Get a free roof estimate today")


def test_strip_code_removes_script_before_text_extraction():
    html = '<script>var x = "CEO John Smith";</script><h3>Real Person</h3>'
    assert "CEO John Smith" not in _strip_code(html)


# ── tech / ads / gaps ──

def test_tech_and_ads_detection():
    c = collector()
    html = """<script src="https://www.googletagmanager.com/gtag/js?id=AW-123"></script>
              <link href="/wp-content/themes/x.css">
              <script src="https://connect.facebook.net/en_US/fbevents.js"></script>"""
    assert "WordPress" in c.detect_tech(html)
    assert c._any(html, __import__("sellbird.collectors.profile", fromlist=["GOOGLE_ADS"]).GOOGLE_ADS)
    assert c._any(html, __import__("sellbird.collectors.profile", fromlist=["META_PIXEL"]).META_PIXEL)


def test_clean_page_has_no_false_tech():
    assert collector().detect_tech("<html><body><h1>Acme</h1></body></html>") == []


# ── confirmation gate ──

@pytest.mark.asyncio
async def test_only_confirmed_signals_are_collected(state, monkeypatch):
    await seed_signal_catalog(state)
    await state.set_signal_status("TECH_STACK", "confirmed")
    confirmed = await state.confirmed_signal_codes()
    c = collector(confirmed)

    assert c.wants("TECH_STACK")
    assert not c.wants("INCUMBENT_AGENCY")   # proposed, never confirmed

    async def fake_get(url):
        return '<html><link href="/wp-content/x.css"><footer>Powered by <a href="https://ag.com">Agency</a></footer></html>'
    c._get = fake_get
    c.state = state

    cid = await state.add_company(Company(name="Acme", domain="acme.com"))
    obs = await c.profile_company(cid, "acme.com")
    codes = {o["signal_code"] for o in obs}
    assert codes == {"TECH_STACK"}, "unconfirmed signals must not be collected"


@pytest.mark.asyncio
async def test_seeded_catalog_starts_unconfirmed(state):
    n = await seed_signal_catalog(state)
    assert n == len(SIGNAL_CATALOG)
    assert await state.confirmed_signal_codes() == set()
    proposed = await state.get_signal_codes(status="proposed")
    assert len(proposed) == n
    # every proposed signal explains itself to the user
    for sig in proposed:
        assert sig["description"] and sig["cost_note"]


@pytest.mark.asyncio
async def test_user_decision_survives_reseeding(state):
    await seed_signal_catalog(state)
    await state.set_signal_status("SERP_RANK", "rejected")
    await seed_signal_catalog(state)          # e.g. after an upgrade
    codes = {c["code"]: c["status"] for c in await state.get_signal_codes()}
    assert codes["SERP_RANK"] == "rejected", "re-seeding must not undo a user's choice"


@pytest.mark.asyncio
async def test_profile_upgrades_a_name_the_domain_does_not_back(state, monkeypatch):
    cid = await state.add_company(Company(name="Denver, CO | HOA Management Firm",
                                          domain="managementharbor.com"))
    keep = await state.add_company(Company(name="Birch Management", domain="birchmgt.com"))
    derived = await state.add_company(Company(name="Grow With Us", domain="growwithus.us"))
    pages = {
        "managementharbor.com": '<meta property="og:site_name" content="Management Harbor">',
        "birchmgt.com": "<title>Denver HOA | Birch Management Group</title>",
        "growwithus.us": '<meta property="og:site_name" content="Grow Community Management">',
    }

    async def fake_resolve(self, domain):
        return f"https://{domain}", pages[domain]

    async def fake_first(self, site, paths):
        return "", ""

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr(ProfileCollector, "_first_present", fake_first)
    async with ProfileCollector(state, {"TECH_STACK"}) as c:
        await c.run([{"id": cid, "name": "Denver, CO | HOA Management Firm",
                      "domain": "managementharbor.com"},
                     {"id": keep, "name": "Birch Management", "domain": "birchmgt.com"},
                     {"id": derived, "name": "Grow With Us", "domain": "growwithus.us"}])
    import sqlite3
    with closing(sqlite3.connect(state.db_path)) as db:
        names = dict(db.execute("SELECT domain, name FROM companies"))
    assert names["managementharbor.com"] == "Management Harbor"
    assert names["birchmgt.com"] == "Birch Management"   # already right: untouched
    assert names["growwithus.us"] == "Grow Community Management"   # was domain-derived


@pytest.mark.asyncio
@pytest.mark.parametrize("current,domain,homepage,expected", [
    ("Roofing Services in Denver", "kettlemanroofing.com", "Kettleman Roofing", "Kettleman Roofing"),
    ("Plumbing Services in Austin", "acmeplumbing.com", "Acme Plumbing", "Acme Plumbing"),
    ("Contact Us", "contactcraft.com", "ContactCraft", "ContactCraft"),
    ("Birch Management", "birchmgt.com", "Birch Management Group", "Birch Management"),
    ("NVCM", "nvcmnet.com", "NVCM Group", "NVCM"),
    ("Northvale Association of Community Managers", "nacm.org",
     "Northvale Association of Community Managers Group", "Northvale Association of Community Managers"),
    ("Grow With Us", "growwithus.us", "Grow Community Management", "Grow Community Management"),
    ("Roofing Services in Denver", "kettlemanroofing.com", "", "Roofing Services in Denver"),
])
async def test_profile_repairs_weak_names_and_retains_brands(
        state, monkeypatch, current, domain, homepage, expected):
    cid = await state.add_company(Company(name=current, domain=domain))
    pid = await state.add_prospect(Prospect(company_id=cid, company=current,
                                            first_name="Test", last_name="Person"))

    async def fake_resolve(self, domain):
        return f"https://{domain}", f"<title>{homepage}</title>"

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr("sellbird.collectors.profile.asyncio.sleep", no_sleep)
    async with ProfileCollector(state, set()) as c:
        await c.run([{"id": cid, "name": current, "domain": domain}])
    import sqlite3
    with closing(sqlite3.connect(state.db_path)) as db:
        assert db.execute("SELECT name FROM companies WHERE id = ?", (cid,)).fetchone() == (expected,)
        assert db.execute("SELECT company FROM prospects WHERE id = ?", (pid,)).fetchone() == (expected,)


@pytest.mark.asyncio
@pytest.mark.parametrize("industry", ["Landscaping", "Electrical"])
@pytest.mark.parametrize("use_fallback", [False, True])
async def test_profile_uses_homepage_brand_over_service_location_title(
        state, monkeypatch, industry, use_fallback):
    from sellbird.collectors.discover import name_from_domain
    domain = f"kettleman{industry.lower()}.com"
    brand = f"Kettleman {industry}"
    label = f"{industry} Services in Denver"
    current = name_from_domain(domain) if use_fallback else label
    cid = await state.add_company(Company(name=current, domain=domain))
    pid = await state.add_prospect(Prospect(company_id=cid, company=current))

    async def fake_resolve(self, domain):
        return f"https://{domain}", (
            f'<meta property="og:site_name" content="{brand}"><title>{label}</title>')

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr("sellbird.collectors.profile.asyncio.sleep", no_sleep)
    async with ProfileCollector(state, set()) as c:
        await c.run([{"id": cid, "name": current, "domain": domain}])
    assert (await state.get_company_by_domain(domain)).name == brand
    assert (await state.get_prospect(pid)).company == brand


# ── online booking, in Hungarian ──

@pytest.mark.parametrize("html", [
    '<a href="/idopontfoglalas">Időpontfoglalás</a>',
    '<a href="#booking"><span>Online</span> id&#337;pontfoglal&aacute;s</a>',
    "<button>Foglalj időpontot!</button>",
    '<a href="/foglalas">Foglaljon most időpontot</a>',
    '<a href="/idopont">Kérjen időpontot</a>',
    '<a href="/szobak">Szobafoglalás</a>',
    '<a href="/asztal">Asztalfoglalás</a>',
    '<a href="/foglalas">FOGLALÁS</a>',
    '<a href="/orvosok">Orvos foglalás</a>',
    '<a href="/naptar">Időpont</a>',
    '<a href="/bejelentkezes">Bejelentkezés</a>',
    '<a href="/uj">Új páciens bejelentkezés itt</a>',
])
def test_hungarian_booking_links_are_recognised(html):
    assert books_in_hungarian(html)


@pytest.mark.parametrize("html", [
    "<p>Időpontfoglalás telefonon munkanapokon.</p>",                   # prose
    '<a href="tel:+3610000000">Időpontfoglalás: +36 1 000 0000</a>',    # by phone
    '<a href="mailto:info@acme.example">Időpontfoglalás</a>',
    '<a href="/fiok/belepes">Bejelentkezés</a>',                        # signing in
    '<a href="/wp-login.php">Online bejelentkezés</a>',
    '<a href="/uzem">Foglalkozás-egészségügy</a>',                      # occupational health
    '<a href="/ber">Egyszerűsített foglalkoztatás</a>',                 # employment
    '<a href="/kapcsolat">Kapcsolat</a>',
    "<script>var a = '<a href=\"/x\">Időpontfoglalás</a>'</script>",
])
def test_other_hungarian_wording_is_not_booking(html):
    assert not books_in_hungarian(html)


@pytest.mark.parametrize("link, missing", [
    ('<a href="/idopontfoglalas">Időpontfoglalás</a>', 0),
    ('<a href="https://acme.salonic.hu">Naptár</a>', 0),
    ('<a href="/kapcsolat">Kapcsolat</a>', 1),
])
@pytest.mark.asyncio
async def test_the_booking_signal_reads_hungarian_sites(link, missing):
    c = ProfileCollector(None, {"NO_ONLINE_BOOKING"})

    async def get(url):
        return f"<html><body>{'x' * 600}{link}</body></html>" if url == "https://acme.example" else ""

    c._get = get
    [seen] = await c.profile_company("c1", "acme.example")
    assert (seen["signal_code"], seen["value_num"]) == ("NO_ONLINE_BOOKING", missing)


# ── Stop ──

def _three_sites():
    return [Company(name=n, domain=f"{n.lower()}.example") for n in ("Alpha", "Bravo", "Charlie")]


async def _quiet_sites(monkeypatch, on_read=None):
    """Sites that answer with nothing worth noting, and no pause between them."""
    async def fake_resolve(self, domain):
        if on_read:
            await on_read(domain)
        return f"https://{domain}", "<html></html>"

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr("sellbird.collectors.profile.asyncio.sleep", no_sleep)


@pytest.mark.asyncio
async def test_stop_ends_the_reading_after_the_current_site(state, monkeypatch):
    from sellbird.collectors.profile import request_profile_stop

    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    read = []

    async def press_stop_on_the_first(domain):
        read.append(domain)
        if len(read) == 1:
            await request_profile_stop(state)

    await _quiet_sites(monkeypatch, press_stop_on_the_first)
    async with ProfileCollector(state, set()) as c:
        await c.run(rows)
    assert read == ["alpha.example"], "the site being read finishes; no other starts"
    assert (c.checked, c.stopped) == (1, "stopped")
    assert await state.count_companies_needing_profile() == 2, "the rest wait for the next run"


@pytest.mark.asyncio
async def test_an_old_stop_does_not_block_the_next_run(state, monkeypatch):
    from sellbird.collectors.profile import PROFILE_STOP

    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    await state.set_setting(PROFILE_STOP, "1000.0")   # pressed long before this run
    await _quiet_sites(monkeypatch)
    async with ProfileCollector(state, set()) as c:
        await c.run(rows)
    assert (c.checked, c.stopped) == (3, "")


@pytest.mark.asyncio
async def test_a_run_that_began_earlier_stops_before_its_first_site(state, monkeypatch):
    """A search that goes on to read sites passes its own start: a Stop
    pressed while it was searching keeps it from reading any."""
    import time
    from sellbird.collectors.profile import request_profile_stop

    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    await request_profile_stop(state)
    read = []

    async def note(domain):
        read.append(domain)

    await _quiet_sites(monkeypatch, note)
    async with ProfileCollector(state, set()) as c:
        c.started = time.time() - 60
        await c.run(rows)
    assert read == [] and (c.checked, c.stopped) == (0, "stopped")


@pytest.mark.asyncio
async def test_profile_companies_reports_what_it_looked_at(state, monkeypatch):
    from sellbird.collectors.profile import profile_companies

    await seed_signal_catalog(state)
    await state.set_signal_status("TECH_STACK", "confirmed")
    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    await _quiet_sites(monkeypatch)
    outcome = {}
    await profile_companies(state, rows, outcome=outcome)
    assert outcome == {"checked": 3, "stopped": ""}


@pytest.mark.asyncio
async def test_site_reading_reports_its_progress(state, monkeypatch):
    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    rows.append({"id": "no-site", "name": "No Site", "domain": ""})   # not counted
    await _quiet_sites(monkeypatch)
    seen = []
    async with ProfileCollector(state, set()) as c:
        c.on_progress = lambda done, total: seen.append((done, total))
        await c.run(rows)
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]


@pytest.mark.asyncio
async def test_a_broken_progress_bar_never_stops_the_reading(state, monkeypatch):
    rows = [{"id": await state.add_company(c), "name": c.name, "domain": c.domain}
            for c in _three_sites()]
    await _quiet_sites(monkeypatch)

    def broken(done, total):
        raise RuntimeError("the page went away")

    async with ProfileCollector(state, set()) as c:
        c.on_progress = broken
        await c.run(rows)
    assert c.checked == 3
