from __future__ import annotations

from urllib.parse import unquote, urljoin, urlsplit, urlunsplit


BWEDL_ORIGIN = "https://bwedl.de"
BWEDL_HOSTNAMES = frozenset({"bwedl.de", "www.bwedl.de"})
BWEDL_TLS_PROTOCOL_ERROR = "net::ERR_SSL_PROTOCOL_ERROR"
ALLOWED_PATH_PREFIXES = frozenset(
    {"/tabellen/", "/ranglisten/", "/vereine/", "/archiv/"}
)


def _has_unsafe_characters(value: str) -> bool:
    return "\\" in value or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    )


def normalize_bwedl_url(href: str, path_prefix: str) -> str | None:
    if (
        not isinstance(href, str)
        or not href
        or path_prefix not in ALLOWED_PATH_PREFIXES
        or _has_unsafe_characters(href)
        or href.startswith("//")
    ):
        return None

    try:
        candidate = urlsplit(urljoin(f"{BWEDL_ORIGIN}/", href))
        port = candidate.port
    except ValueError:
        return None

    decoded_path = unquote(candidate.path)
    if (
        candidate.scheme != "https"
        or candidate.hostname not in BWEDL_HOSTNAMES
        or port not in (None, 443)
        or candidate.username is not None
        or candidate.password is not None
        or _has_unsafe_characters(decoded_path)
        or any(segment in {".", ".."} for segment in decoded_path.split("/"))
        or not candidate.path.startswith(path_prefix)
    ):
        return None

    return urlunsplit(("https", "bwedl.de", candidate.path, "", ""))


def _bwedl_navigation_candidates(url: str) -> tuple[str, str]:
    canonical = next(
        (
            normalized
            for path_prefix in ALLOWED_PATH_PREFIXES
            if (normalized := normalize_bwedl_url(url, path_prefix)) is not None
        ),
        None,
    )
    if canonical is None:
        raise ValueError("unsafe BWEDL navigation URL")

    parts = urlsplit(canonical)
    alternate = urlunsplit(("https", "www.bwedl.de", parts.path, "", ""))
    return canonical, alternate


def navigate_bwedl_sync(page, url: str, **kwargs):
    """Navigate via the canonical host, falling back only for BWEDL TLS errors."""

    candidates = _bwedl_navigation_candidates(url)
    for index, candidate in enumerate(candidates):
        try:
            return page.goto(candidate, **kwargs)
        except Exception as error:
            if (
                BWEDL_TLS_PROTOCOL_ERROR not in str(error)
                or index == len(candidates) - 1
            ):
                raise
            print(
                f"BWEDL TLS protocol error at {candidate}; "
                "retrying with the alternate allowed host."
            )


async def navigate_bwedl_async(page, url: str, **kwargs):
    """Async equivalent of :func:`navigate_bwedl_sync`."""

    candidates = _bwedl_navigation_candidates(url)
    for index, candidate in enumerate(candidates):
        try:
            return await page.goto(candidate, **kwargs)
        except Exception as error:
            if (
                BWEDL_TLS_PROTOCOL_ERROR not in str(error)
                or index == len(candidates) - 1
            ):
                raise
            print(
                f"BWEDL TLS protocol error at {candidate}; "
                "retrying with the alternate allowed host."
            )
