"""Company-inbox fallback: a business that names nobody is reached at its published inbox."""

from types import SimpleNamespace

import pytest
import pytest_asyncio

import sellbird.agents.scout as scout_mod
import sellbird.agents.sender as sender_mod
import sellbird.integrations.email_finder as ef
from sellbird.agents.scout import Scout
from sellbird.agents.sender import Sender
from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect, is_general_address
from sellbird.state import StateManager
from tests.test_outbox_native import Cfg, FakeProvider, make_sender, seed_campaign


def inbox(**kw):
    base = dict(email="info@acme.com", company="Acme Roofing", title="General inbox",
                source=COMPANY_INBOX_SOURCE)
    return Prospect(**{**base, **kw})


# ── model ──

def test_inbox_prospect_is_valid_without_a_name():
    p = inbox()
    assert p.is_company_inbox and p.is_valid()
    assert p.full_name() == "Acme Roofing team"


def test_inbox_needs_an_address_and_named_people_still_need_names():
    assert not inbox(email="").is_valid()
    assert not Prospect(email="a@b.com", title="Owner").is_valid()


def test_render_greets_an_inbox_as_there():
    sender = Sender.__new__(Sender)
    assert sender._render("Hi {{first_name}}, {{company}}", inbox()) == "Hi there, Acme Roofing"
    named = Prospect(first_name="Jo", last_name="Li", title="Owner", company="Acme")
    assert sender._render("Hi {{first_name}}", named) == "Hi Jo"


# ── verification ──

@pytest.mark.parametrize("verdict, expected", [
    ({"status": "safe"}, "verified"),
    ({"status": "valid"}, "verified"),
    ({"status": "spamtrap"}, "invalid"),
    ({"status": "disposable"}, "invalid"),
    ({"status": "unknown"}, None),
    ({"status": "safe", "catch_all": True}, "risky"),
])
def test_reoon_verdicts(verdict, expected):
    assert ef._status_from_verdict(verdict) == expected


@pytest.mark.parametrize("graded, expected", [
    ("verified", "verified"),
    ("risky", "risky"),        # catch-all stays risky: send_to_risky decides
    ("invalid", "invalid"),
    (None, "guess"),           # inconclusive stays a guess: never sent
])
@pytest.mark.asyncio
async def test_published_address_grading(monkeypatch, graded, expected):
    async def mx(domain):
        return "smtp.google.com"

    async def check(email, mx_type, env):
        return graded, graded == "risky"

    monkeypatch.setattr(ef, "get_mx_host", mx)
    monkeypatch.setattr(ef, "_verify_candidate", check)
    assert await ef.verify_published_address("info@acme.com") == expected


@pytest.mark.asyncio
async def test_published_address_without_mail_server_is_invalid(monkeypatch):
    async def no_mx(domain):
        return None

    monkeypatch.setattr(ef, "get_mx_host", no_mx)
    assert await ef.verify_published_address("info@acme.com") == "invalid"


@pytest.mark.parametrize("deliverable, expected", [(True, "valid"), ("false", "unknown"), (None, "unknown")])
@pytest.mark.asyncio
async def test_reoon_role_account_needs_a_real_deliverable_flag(monkeypatch, deliverable, expected):
    class Resp:
        status_code = 200

        def json(self):
            return {"status": "role_account", "is_deliverable": deliverable}

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return Resp()

    monkeypatch.setattr(ef.httpx, "AsyncClient", Client)
    verdict = await ef.verify_reoon("info@acme.com", "key")
    assert verdict["status"] == expected


# ── scout ──

PAGES = {
    "https://acme.com": '<a href="mailto:careers@acme.com">Jobs</a> <a href="mailto:info@acme.com">Email us</a>',
    "https://acme.com/contact": "Write to office@acme.com or partner@other.com",
}


def make_scout(pages, verdict="verified"):
    scout = Scout.__new__(Scout)
    scout.env = None
    scout._seen_prospect_keys = set()

    async def resolve(domain, retries=1):
        home = pages.get("https://acme.com")
        return ("https://acme.com", SimpleNamespace(text=home)) if home is not None else ("", None)

    async def fetch(url, **kw):
        text = pages.get(url)
        return SimpleNamespace(text=text) if text is not None else None

    async def not_dup(prospect):
        return False

    scout._resolve_base_url = resolve
    scout._fetch = fetch
    scout._is_duplicate_prospect = not_dup
    return scout


@pytest.mark.asyncio
async def test_finds_the_most_owner_like_on_domain_address():
    assert await make_scout(PAGES)._find_inbox_address("acme.com") == "office@acme.com"


@pytest.mark.asyncio
async def test_no_usable_address_means_no_inbox():
    pages = {"https://acme.com": '<a href="mailto:careers@acme.com">x</a> noreply@acme.com'}
    assert await make_scout(pages)._find_inbox_address("acme.com") == ""


@pytest.mark.asyncio
async def test_inbox_prospect_carries_its_verification(monkeypatch):
    async def graded(email, env=None):
        return "verified"

    monkeypatch.setattr(scout_mod, "verify_published_address", graded)
    p = await make_scout(PAGES)._company_inbox_prospect("c1", "acme.com", "Acme Roofing", "Roofing")
    assert p.email == "office@acme.com" and p.email_status == "verified"
    assert p.is_company_inbox and p.company_id == "c1"


@pytest.mark.asyncio
async def test_a_personal_address_is_not_a_company_inbox():
    # Jane may have been skipped on purpose as non-ICP; she isn't "the team".
    pages = {"https://acme.com": "Jane Doe, receptionist: jane.doe@acme.com"}
    assert await make_scout(pages)._find_inbox_address("acme.com") == ""


@pytest.mark.parametrize("html", [
    '<a href="mailto:%20info@acme.com">Email</a>',
    '<a href="MAILTO:Info@Acme.com?subject=Quote">Email</a>',
    "Email us at info@acme.com.",
    "Email us at %20info@acme.com",
])
@pytest.mark.asyncio
async def test_published_address_is_cleaned(html):
    assert await make_scout({"https://acme.com": html})._find_inbox_address("acme.com") == "info@acme.com"


# ── fallback only when the company has nobody ──

def fallback_scout(team, existing=(), duplicate=False):
    """A Scout whose team page, email resolution and DB are stand-ins."""
    scout = Scout.__new__(Scout)
    scout._seen_prospect_keys = set()
    scout.inbox_calls = 0

    async def scrape(domain):
        return team

    async def resolve(first, last, domain):
        return f"{first.lower()}@acme.com", "verified"

    async def is_dup(prospect):
        return duplicate

    async def existing_contacts(company_id):
        return list(existing)

    async def inbox_prospect(*args, **kw):
        scout.inbox_calls += 1
        return inbox()

    scout._scrape_team_page = scrape
    scout._title_matches_icp = lambda title: True
    scout._resolve_email = resolve
    scout._infer_seniority = lambda title: ""
    scout._is_duplicate_prospect = is_dup
    scout._company_inbox_prospect = inbox_prospect
    scout.state = SimpleNamespace(get_contacts_for_company=existing_contacts)
    return scout


OWNER = [{"first_name": "Jo", "last_name": "Li", "title": "Owner"}]


@pytest.mark.asyncio
async def test_inbox_used_when_the_site_names_nobody():
    scout = fallback_scout(team=[])
    contacts = await scout._contacts_from_company("c1", "acme.com", "Acme", "Roofing")
    assert [p.is_company_inbox for p in contacts] == [True]


@pytest.mark.asyncio
async def test_no_inbox_when_the_named_owner_is_already_a_prospect():
    # A revisit: the owner is skipped as a duplicate, but the company must
    # not be emailed a second time through info@.
    scout = fallback_scout(team=OWNER, duplicate=True)
    assert await scout._contacts_from_company("c1", "acme.com", "Acme", "Roofing") == []
    assert scout.inbox_calls == 0


@pytest.mark.asyncio
async def test_no_inbox_when_the_company_already_has_a_contact():
    # Someone at the company came from another source (LinkedIn, a job board).
    known = Prospect(first_name="Jo", last_name="Li", title="Owner", email="jo@acme.com")
    scout = fallback_scout(team=[], existing=[known])
    assert await scout._contacts_from_company("c1", "acme.com", "Acme", "Roofing") == []
    assert scout.inbox_calls == 0


@pytest.mark.asyncio
async def test_no_inbox_without_a_company_record():
    scout = fallback_scout(team=[])
    assert await scout._contacts_from_company("", "acme.com", "Acme", "Roofing") == []
    assert scout.inbox_calls == 0


# ── writer ──

def test_inbox_prospects_get_their_own_campaign():
    from sellbird.agents.writer import Writer
    writer = Writer.__new__(Writer)
    writer.config = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(provider="gmail")))
    named = Prospect(first_name="Jo", last_name="Li", title="Owner", industry="Roofing", email="jo@a.com")
    batches = writer._group_prospects([named, inbox(industry="Roofing")])
    assert set(batches) == {"Roofing-outreach", "Roofing-inbox-outreach"}


class SequenceBrain:
    def __init__(self, steps):
        self.steps = steps

    def load_prompt(self, name, **kw):
        return "prompt"

    async def think_json(self, prompt, **kw):
        return self.steps


def sequence_writer(steps):
    from sellbird.agents.writer import Writer
    writer = Writer.__new__(Writer)
    writer.brain = SequenceBrain(steps)
    writer.skills = ""
    writer.config = SimpleNamespace(
        product=SimpleNamespace(name="P", description="D", key_benefits=[], pricing=""),
        persona=SimpleNamespace(name="S", company="C", role="R", tone="t"),
    )
    return writer


@pytest.mark.parametrize("var", [
    "{{first_name}}", "{{last_name}}", "{{title}}",
    "{{ first_name }}", "{{First_Name}}", "{{firstName}}", "{{Title}}",
])
@pytest.mark.asyncio
async def test_inbox_sequence_using_a_person_variable_is_rejected(var):
    # "as General inbox at Acme" must never be rendered and sent.
    steps = [
        {"step": 1, "subject": "quick one", "body": f"Hi {var}, who answers at {{{{company}}}}?", "delay_days": 0},
        {"step": 2, "subject": "following up", "body": "Still curious about {{company}}?", "delay_days": 3},
    ]
    assert await sequence_writer(steps)._write_sequence([inbox(industry="Roofing")]) == []


@pytest.mark.asyncio
async def test_inbox_sequence_with_company_only_is_kept():
    steps = [
        {"step": 1, "subject": "quick one", "body": "Hi there, who answers at {{company}}?", "delay_days": 0},
    ]
    out = await sequence_writer(steps)._write_sequence([inbox(industry="Roofing")])
    # Sellbird signs it with the persona's first name.
    assert [s.body for s in out] == ["Hi there, who answers at {{company}}?\n\nS"]


# ── channels.email.company_inboxes_only ──

def only_config(on=True):
    return SimpleNamespace(channels=SimpleNamespace(
        email=SimpleNamespace(company_inboxes_only=on),
        linkedin=SimpleNamespace(enabled=True)))


def test_company_inboxes_only_is_off_by_default():
    from sellbird.config import EmailChannelConfig, company_inboxes_only
    assert EmailChannelConfig().company_inboxes_only is False
    assert company_inboxes_only(only_config()) is True
    assert company_inboxes_only(SimpleNamespace()) is False


@pytest.mark.parametrize("email, general", [
    ("info@acme.com", True), ("Iroda@Acme.com", True), ("titkarsag@acme.com", True),
    ("jane.doe@acme.com", False), ("jane@acme.com", False), ("info.jane@acme.com", False),
    ("info", False), ("", False), (None, False),
])
def test_general_addresses(email, general):
    assert is_general_address(email) is general


@pytest.mark.asyncio
async def test_scout_never_looks_for_people():
    scout = fallback_scout(team=OWNER)
    scout.config = only_config()

    async def never(*args):
        raise AssertionError("looked up a named person")

    scout._scrape_team_page = scout._resolve_email = never
    contacts = await scout._contacts_from_company("c1", "acme.com", "Acme", "Roofing")
    assert [p.is_company_inbox for p in contacts] == [True]
    # A revisit doesn't add the company twice.
    covered = fallback_scout(team=OWNER, existing=[inbox()])
    covered.config = only_config()
    assert await covered._contacts_from_company("c1", "acme.com", "Acme", "Roofing") == []


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.asyncio
async def test_strategies_that_only_find_people_are_skipped(on):
    scout = Scout.__new__(Scout)
    scout.config = only_config(on)
    scout.env = SimpleNamespace(linkedin_email="me@example.com")
    scout.brain = SimpleNamespace(load_skills_for_agent=lambda name: "")
    ran = []

    def strategy(name):
        async def run():
            ran.append(name)
            return 0
        return run

    people = ["hunter", "linkedin", "profile_search"]
    for name in people + ["known_companies", "hiring_boards", "company_discovery"]:
        setattr(scout, f"_prospect_via_{name}", strategy(name))

    async def log_action(**kw):
        pass

    scout.state = SimpleNamespace(log_action=log_action)
    await scout.run()
    assert {"known_companies", "hiring_boards", "company_discovery"} <= set(ran)
    assert set(people) <= set(ran) if not on else not set(people) & set(ran)


@pytest.mark.asyncio
async def test_a_hungarian_contact_page_is_read():
    pages = {"https://acme.com": "<p>Üdvözöljük</p>",
             "https://acme.com/kapcsolat": "jane.doe@acme.com, iroda@acme.com"}
    assert await make_scout(pages)._find_inbox_address("acme.com") == "iroda@acme.com"


@pytest_asyncio.fixture
async def db(tmp_path):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    return state


async def add(state, **kw):
    return await state.get_prospect(await state.add_prospect(
        Prospect(**{**dict(email_status="verified", company="Acme", title="Owner"), **kw})))


@pytest.mark.asyncio
async def test_the_send_gate_cancels_cold_email_to_a_person(db, monkeypatch):
    async def no_sync(config, state):
        pass

    monkeypatch.setattr(sender_mod, "sync_sending_mode", no_sync)
    sender = Sender.__new__(Sender)
    sender.state, sender.config = db, only_config()
    # However it got here: an imported contact, or one queued before the switch.
    person = await add(db, first_name="Jo", last_name="Li", email="jo@acme.com", source="import")
    item = {"kind": "sequence", "step": 1, "to_email": "jo@acme.com", "subject": "s", "body": "b"}
    assert await sender._blocked(item, person, False) == ("cancelled", sender_mod.NAMED_ADDRESS_REASON)


@pytest.mark.asyncio
async def test_people_do_not_count_as_ready_to_write(db):
    await add(db, first_name="Jo", last_name="Li", email="jo@acme.com")
    await add(db, email="info@acme.test", title="General inbox", source=COMPANY_INBOX_SOURCE)
    # Counting Jo would keep choosing write_campaign with nothing to write.
    assert await db.count_writable_prospects() == 2
    assert await db.count_writable_prospects(True) == 1
    assert (await db.get_state_summary(True))["writable_prospects"] == 1


@pytest.mark.parametrize("on, reached", [
    (True, ["info@acme.test"]), (False, ["info@acme.test", "jo@acme.com"])])
@pytest.mark.asyncio
async def test_only_company_inboxes_are_staged_and_sent(db, monkeypatch, on, reached):
    monkeypatch.setattr(Cfg.channels.email, "company_inboxes_only", on, raising=False)
    monkeypatch.setattr(Cfg.channels.email, "require_approval", True)   # restored after
    jo = await add(db, first_name="Jo", last_name="Li", email="jo@acme.com")
    team = await add(db, email="info@acme.test", title="General inbox",
                     company="Acme Roofing", source=COMPANY_INBOX_SOURCE)
    provider = FakeProvider()
    await seed_campaign(db, [jo.id, team.id])
    await make_sender(db, provider, require_approval=False).run()
    assert sorted({row["to_email"] for row in await db.get_outbox()}) == reached
    assert sorted(m["to"] for m in provider.sent) == reached


@pytest.mark.asyncio
async def test_queued_cold_email_is_cancelled_but_a_reply_still_goes(db, monkeypatch):
    monkeypatch.setattr(Cfg.channels.email, "company_inboxes_only", True, raising=False)
    monkeypatch.setattr(Cfg.channels.email, "require_approval", True)
    jo = await add(db, first_name="Jo", last_name="Li", email="jo@acme.com")
    for kind in ("sequence", "reply"):
        await db.add_outbox_item(
            prospect_id=jo.id, to_email="jo@acme.com", subject=f"a {kind}", body="Shall we talk?",
            send_at="2020-01-01T00:00:00", status="approved", campaign_id="c1", step=1, kind=kind)
    provider = FakeProvider()
    await make_sender(db, provider).run()
    assert [m["subject"] for m in provider.sent] == ["a reply"]
    [cold] = [row for row in await db.get_outbox() if row["kind"] == "sequence"]
    assert (cold["status"], cold["error"]) == ("cancelled", sender_mod.NAMED_ADDRESS_REASON)
