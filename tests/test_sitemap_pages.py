"""SITE_PAGE_COUNT: a sitemap index lists sitemaps, not pages.

WordPress, Yoast and Rank Math serve /sitemap.xml as an index of a few other
sitemaps. Counting its <loc> entries made a site with hundreds of pages read
as a four-page one, and the writer then told its owner so.
"""

import pytest

from sellbird.collectors.profile import MAX_CHILD_SITEMAPS, ProfileCollector

HOME = "<html><body>" + "x" * 600 + "</body></html>"
SITE = "https://acme.example"


def urlset(*paths, lastmod="2026-01-01"):
    return ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{SITE}{p}</loc><lastmod>{lastmod}</lastmod></url>" for p in paths)
            + "</urlset>")


def index(*urls):
    return ('<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in urls) + "</sitemapindex>")


def collector(pages: dict[str, str]):
    c = ProfileCollector(None, {"SITE_PAGE_COUNT", "BLOG_STALE"})
    c.requested = []

    async def fake_get(url):
        c.requested.append(url)
        return pages.get(url, "")

    c._get = fake_get
    return c


async def read(pages):
    c = collector({SITE: HOME, **pages})
    obs = await c.profile_company("c1", "acme.example")
    return {o["signal_code"]: o for o in obs}, c.requested


@pytest.mark.asyncio
async def test_a_plain_sitemap_counts_its_pages():
    got, _ = await read({f"{SITE}/sitemap.xml": urlset("/", "/about", "/contact")})
    assert got["SITE_PAGE_COUNT"]["value_num"] == 3


@pytest.mark.asyncio
async def test_an_index_counts_the_pages_in_its_sitemaps():
    got, _ = await read({
        f"{SITE}/sitemap.xml": index(f"{SITE}/page-sitemap.xml", f"{SITE}/post-sitemap.xml"),
        f"{SITE}/page-sitemap.xml": urlset("/", "/about", "/contact", lastmod="2025-01-01"),
        f"{SITE}/post-sitemap.xml": urlset(*[f"/news/{i}" for i in range(40)], lastmod="2026-02-01"),
    })
    assert got["SITE_PAGE_COUNT"]["value_num"] == 43
    assert got["BLOG_STALE"]["value_text"] == "newest content 2026-02-01"


@pytest.mark.asyncio
async def test_escaped_addresses_in_an_index_are_followed():
    child = f"{SITE}/index.php?type=sitemap&page=1"
    got, requested = await read({
        f"{SITE}/sitemap.xml": index(child.replace("&", "&amp;")),
        child: urlset("/", "/about"),
    })
    assert child in requested
    assert got["SITE_PAGE_COUNT"]["value_num"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("why, pages", [
    ("a listed sitemap won't load", {
        f"{SITE}/sitemap.xml": index(f"{SITE}/page-sitemap.xml", f"{SITE}/gone-sitemap.xml"),
        f"{SITE}/page-sitemap.xml": urlset("/", "/about")}),
    ("an index of indexes", {
        f"{SITE}/sitemap.xml": index(f"{SITE}/more.xml"),
        f"{SITE}/more.xml": index(f"{SITE}/page-sitemap.xml"),
        f"{SITE}/page-sitemap.xml": urlset("/")}),
    ("an empty index", {f"{SITE}/sitemap.xml": index()}),
])
async def test_a_count_that_cant_be_complete_is_left_unknown(why, pages):
    got, _ = await read(pages)
    assert "SITE_PAGE_COUNT" not in got, why


@pytest.mark.asyncio
async def test_a_sitemap_on_another_site_is_never_fetched():
    other = "https://elsewhere.example/sitemap-1.xml"
    got, requested = await read({f"{SITE}/sitemap.xml": index(other), other: urlset("/")})
    assert other not in requested
    assert "SITE_PAGE_COUNT" not in got


@pytest.mark.asyncio
async def test_a_big_index_is_not_read_through():
    children = [f"{SITE}/s{i}.xml" for i in range(MAX_CHILD_SITEMAPS + 1)]
    got, requested = await read({f"{SITE}/sitemap.xml": index(*children),
                                 **{u: urlset("/") for u in children}})
    assert not set(children) & set(requested)
    assert "SITE_PAGE_COUNT" not in got


@pytest.mark.asyncio
async def test_the_www_form_of_the_same_site_is_followed():
    child = "https://www.acme.example/page-sitemap.xml"
    got, _ = await read({f"{SITE}/sitemap.xml": index(child), child: urlset("/", "/a", "/b", "/c")})
    assert got["SITE_PAGE_COUNT"]["value_num"] == 4
