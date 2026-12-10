import importlib

import pytest

import archive_scraper
import archive_tables_scraper
import club_scraper
import league_scraper
import ranking_scraper


def _normalize(href: str, path_prefix: str):
    urls = importlib.import_module("pipeline.urls")
    return urls.normalize_bwedl_url(href, path_prefix)


class _SyncTlsFallbackPage:
    def __init__(self) -> None:
        self.goto_calls = []

    def goto(self, url: str, **kwargs):
        self.goto_calls.append((url, kwargs))
        if len(self.goto_calls) == 1:
            raise RuntimeError("Page.goto: net::ERR_SSL_PROTOCOL_ERROR")
        return "response"


class _AsyncTlsFallbackPage:
    def __init__(self) -> None:
        self.goto_calls = []

    async def goto(self, url: str, **kwargs):
        self.goto_calls.append((url, kwargs))
        if len(self.goto_calls) == 1:
            raise RuntimeError("Page.goto: net::ERR_SSL_PROTOCOL_ERROR")
        return "response"


@pytest.mark.parametrize(
    ("case", "href", "path_prefix", "expected"),
    [
        (
            "league",
            "https://bwedl.de/tabellen/bezirksliga/?token=secret#round",
            "/tabellen/",
            "https://bwedl.de/tabellen/bezirksliga/",
        ),
        (
            "ranking",
            "https://www.bwedl.de:443/ranglisten/a-klasse/",
            "/ranglisten/",
            "https://bwedl.de/ranglisten/a-klasse/",
        ),
        (
            "club",
            "vereine/example/",
            "/vereine/",
            "https://bwedl.de/vereine/example/",
        ),
        (
            "archive-season",
            "/archiv/2025-2026/",
            "/archiv/",
            "https://bwedl.de/archiv/2025-2026/",
        ),
        (
            "archive-sub-link",
            "https://bwedl.de/archiv/2025-2026/ranglisten/",
            "/archiv/",
            "https://bwedl.de/archiv/2025-2026/ranglisten/",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) and value in {
        "league", "ranking", "club", "archive-season", "archive-sub-link"
    } else None,
)
def test_normalize_bwedl_url_accepts_each_scraper_path(
    case: str, href: str, path_prefix: str, expected: str
) -> None:
    assert _normalize(href, path_prefix) == expected


@pytest.mark.parametrize(
    "href",
    [
        "http://www.bwedl.de/tabellen/a/",
        "https://external.example/tabellen/a/",
        "https://stats.www.bwedl.de/tabellen/a/",
        "https://www.bwedl.de:444/tabellen/a/",
        "https://user@www.bwedl.de/tabellen/a/",
        "//external.example/tabellen/a/",
        "/tabellen\\external.example/a/",
        "/tabellen/a/\nhttps://external.example/",
        "/ranglisten/a/",
    ],
)
def test_normalize_bwedl_url_rejects_unsafe_navigation(href: str) -> None:
    assert _normalize(href, "/tabellen/") is None


def test_sync_navigation_falls_back_to_www_for_tls_protocol_error() -> None:
    urls = importlib.import_module("pipeline.urls")
    page = _SyncTlsFallbackPage()

    response = urls.navigate_bwedl_sync(
        page,
        "https://bwedl.de/tabellen/",
        wait_until="load",
    )

    assert response == "response"
    assert page.goto_calls == [
        ("https://bwedl.de/tabellen/", {"wait_until": "load"}),
        ("https://www.bwedl.de/tabellen/", {"wait_until": "load"}),
    ]


def test_async_navigation_falls_back_to_www_for_tls_protocol_error() -> None:
    urls = importlib.import_module("pipeline.urls")
    page = _AsyncTlsFallbackPage()

    navigation = urls.navigate_bwedl_async(
        page,
        "https://bwedl.de/archiv/",
        wait_until="networkidle",
    )
    with pytest.raises(StopIteration) as completed:
        navigation.send(None)
    response = completed.value.value

    assert response == "response"
    assert page.goto_calls == [
        ("https://bwedl.de/archiv/", {"wait_until": "networkidle"}),
        ("https://www.bwedl.de/archiv/", {"wait_until": "networkidle"}),
    ]


def test_navigation_does_not_retry_non_tls_failures() -> None:
    urls = importlib.import_module("pipeline.urls")

    class Page:
        def __init__(self) -> None:
            self.goto_calls = []

        def goto(self, url: str, **kwargs):
            self.goto_calls.append((url, kwargs))
            raise RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED")

    page = Page()
    with pytest.raises(RuntimeError, match="ERR_NAME_NOT_RESOLVED"):
        urls.navigate_bwedl_sync(page, "https://bwedl.de/tabellen/")

    assert page.goto_calls == [("https://bwedl.de/tabellen/", {})]


@pytest.mark.parametrize(
    ("module", "path_prefix"),
    [
        (league_scraper, "/tabellen/"),
        (ranking_scraper, "/ranglisten/"),
        (club_scraper, "/vereine/"),
        (archive_scraper, "/archiv/"),
        (archive_tables_scraper, "/archiv/"),
    ],
)
def test_every_scraper_uses_shared_navigation_helper(module, path_prefix: str) -> None:
    urls = importlib.import_module("pipeline.urls")

    assert module.normalize_bwedl_url is urls.normalize_bwedl_url
    assert module.normalize_bwedl_url(
        f"https://external.example{path_prefix}item/", path_prefix
    ) is None
