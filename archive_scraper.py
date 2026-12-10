
import argparse
import asyncio
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)
import json
import re
from pathlib import Path
from pipeline.archive_players import (
    archive_segment_id,
    merge_archive_entries,
    parse_archive_ranking_table,
)
from pipeline.diagnostics import AsyncDiagnosticSession, scraper_status
from pipeline.urls import BWEDL_ORIGIN, navigate_bwedl_async, normalize_bwedl_url

BASE_URL = BWEDL_ORIGIN
ARCHIVE_URL = f"{BASE_URL}/archiv/"
ARCHIVE_SEASON_PATTERN = re.compile(
    r"(?<!\d)(\d{4}|\d{2})\s*[/\-]\s*(\d{4}|\d{2})(?!\d)"
)


class ArchiveSegmentCollisionError(RuntimeError):
    """Retain both source locations for a duplicate immutable segment."""


ARCHIVE_RANKING_TABLE_EXTRACTOR_JS = r'''() => {
    const extracted = [];
    const processedSet = new Set();

    function rowValues(row) {
        return Array.from(row.cells).map((cell) => cell.innerText.trim());
    }

    function isSemanticHeaderRow(row) {
        const values = rowValues(row);
        return (
            values.some((value) => /^(?:Pl\.?|Platz|Rang)$/i.test(value))
            && values.some((value) => /^(?:ID|Nr\.?)$/i.test(value))
            && values.some((value) => /^(?:Name|Vorname|Nachname)$/i.test(value))
            && values.some((value) => /^Gesamt$/i.test(value))
        );
    }

    function extractTableData(table, league) {
        const theadRows = Array.from(table.querySelectorAll('thead tr'));
        const headerRow = (
            theadRows.find(isSemanticHeaderRow)
            || Array.from(table.rows).slice(0, 5).find(isSemanticHeaderRow)
        );
        if (!headerRow) return null;

        const rows = Array.from(table.tBodies)
            .flatMap((body) => Array.from(body.rows))
            .filter((row) => row !== headerRow)
            .map((row) => Array.from(row.querySelectorAll('td'))
                .map((cell) => cell.innerText.trim()))
            .filter((row) => row.length >= 3);
        return { league, headers: rowValues(headerRow), rows };
    }

    function addTable(table, league) {
        if (processedSet.has(table)) return;
        processedSet.add(table);
        const data = extractTableData(table, league);
        if (data) extracted.push(data);
    }

    function leagueFromText(source) {
        const text = (source || '').trim();
        if (text.includes('Bezirksoberliga')) return 'Bezirksoberliga';
        if (text.includes('Bezirksliga')) return 'Bezirksliga';
        if (text.includes('A-Klasse')) return 'A-Klasse';
        if (text.includes('B-Klasse')) return 'B-Klasse';
        if (text.includes('C-Klasse')) return 'C-Klasse';
        return '';
    }

    const leagueHeadings = Array.from(
        document.querySelectorAll('b, strong, h2, h3, h4, div')
    );
    leagueHeadings.forEach((heading) => {
        const league = leagueFromText(heading.innerText);
        if (!league) return;

        let sibling = heading.nextElementSibling;
        let count = 0;
        while (sibling && count < 10) {
            if (sibling.tagName === 'TABLE') {
                addTable(sibling, league);
                break;
            }
            sibling = sibling.nextElementSibling;
            count += 1;
        }
    });

    document.querySelectorAll('table').forEach((table) => {
        if (processedSet.has(table)) return;

        let sibling = table.previousElementSibling;
        let league = '';
        let count = 0;
        while (sibling && count < 10 && !league) {
            league = leagueFromText(sibling.innerText);
            sibling = sibling.previousElementSibling;
            count += 1;
        }
        if (league) addTable(table, league);
    });

    return extracted;
}'''


def _canonical_archive_season_match(match: re.Match[str]) -> str | None:
    start = int(match.group(1))
    if len(match.group(1)) == 2:
        start += 1900 if start >= 70 else 2000
    end = int(match.group(2))
    if len(match.group(2)) == 2:
        end += (start // 100) * 100
        if end < start:
            end += 100
    if end - start not in {1, 2}:
        return None
    return f"{start:04d}/{end:04d}"


def _archive_season_signal(value: object) -> tuple[bool, str | None]:
    if not isinstance(value, str):
        return False, None
    matches = list(ARCHIVE_SEASON_PATTERN.finditer(value))
    if not matches:
        return False, None
    seasons = [_canonical_archive_season_match(match) for match in matches]
    unique = set(seasons)
    if None in unique or len(unique) != 1:
        return True, None
    return True, seasons[0]


def _canonical_archive_season(value: object) -> str | None:
    return _archive_season_signal(value)[1]


def _archive_season_link(href: str, text: str) -> tuple[str, str] | None:
    safe_url = normalize_bwedl_url(href, "/archiv/")
    if not safe_url or not isinstance(text, str):
        return None
    text_season = _canonical_archive_season(text)
    url_season = _canonical_archive_season(safe_url)
    if text_season and url_season and text_season != url_season:
        return None
    season = text_season or url_season
    return (season, safe_url) if season else None


def is_archive_season_link(href: str, text: str) -> bool:
    return _archive_season_link(href, text) is not None


def is_archive_sub_link(href: str, text: str) -> bool:
    return (
        isinstance(text, str)
        and normalize_bwedl_url(href, "/archiv/") is not None
    )


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("."),
        help="Directory for candidate output files",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("artifacts"),
        help="Directory for failure diagnostics",
    )
    return parser.parse_args(argv)

def save_archive_data(data, output_dir=Path(".")) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "archive_data.js"
    js_content = (
        "window.ARCHIVE_DATA = "
        f"{json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)};\n"
    )
    output_path.write_text(js_content, encoding="utf-8", newline="\n")
    return output_path


def _archive_sub_link_for_season(
    href: object, text: object, expected_season: str
) -> str | None:
    safe_url = normalize_bwedl_url(href, "/archiv/")
    if safe_url is None or not isinstance(text, str):
        return None
    url_present, url_season = _archive_season_signal(safe_url)
    text_present, text_season = _archive_season_signal(text)
    if not url_present or url_season != expected_season:
        return None
    if text_present and text_season != expected_season:
        return None
    return safe_url


async def scrape_archive(output_dir=Path("."), artifacts_dir=Path("artifacts")):
    print(f"Starting Archive Scrape from {ARCHIVE_URL}")
    async with AsyncDiagnosticSession(
        async_playwright, artifacts_dir, "archive_scraper"
    ) as diagnostics:
        page = diagnostics.page
        
        # Extract Season Links
        await navigate_bwedl_async(page, ARCHIVE_URL, wait_until="networkidle")
        
        # Extract All Archive Links
        season_links = await page.evaluate('''() => {
            const links = Array.from(document.querySelectorAll('a'));
            return links
                .filter(a => a.href.includes('/archiv/'))
                .map(a => ({ href: a.href, text: a.innerText.trim() }));
        }''')

        print(f"DEBUG: found {len(season_links)} raw archive links.")

        # Deduplicate and Filter
        unique_seasons = {}
        for s in season_links:
            parsed_link = _archive_season_link(s.get("href"), s.get("text"))
            if parsed_link is None:
                continue
            season, href = parsed_link
            current = unique_seasons.get(season)
            if current is None or href < current:
                unique_seasons[season] = href

        ordered_seasons = sorted(
            unique_seasons.items(),
            key=lambda item: tuple(int(part) for part in item[0].split("/")),
            reverse=True,
        )
        
        print(f"DEBUG: Unique seasons to scrape: {unique_seasons}")
        
        all_entries = []
        segment_provenance = {}

        if not unique_seasons:
            raise RuntimeError("No unique archive seasons found")
        
        failures = []
        for clean_season, url in ordered_seasons:
            season_name = f"Saison {clean_season}"
            print(f"--------------------------------------------------")
            print(f"Starting Scrape for Season: {season_name}")
            print(f"  Landing URL: {url}")
            
            try:
                await navigate_bwedl_async(page, url, wait_until="networkidle")
                
                # Check for "Ranglisten" sub-link if tables not immediately obvious
                sub_link = await page.evaluate('''() => {
                    const links = Array.from(document.querySelectorAll('a'));
                    
                    // Filter out main nav links or generic links
                    const candidates = links.filter(a => {
                        const h = a.href.toLowerCase();
                        // Must not be the main ranking page or home
                        if (h.endsWith("/ranglisten/") || h === "https://www.bwedl.de/") return false;
                        // Must be in archive or contain season years
                        return h.includes("/archiv/") || h.match(/\\d{4}.\\d{4}/);
                    });

                    // Try exact "Ranglisten" match first within candidates
                    let rankLink = candidates.find(a => a.innerText.toLowerCase().includes("ranglisten"));
                    
                    // Fallback: Try finding a link text that contains the season years
                    if (!rankLink) {
                         const urlParts = window.location.href.split('/');
                         const seasonPart = urlParts[urlParts.length - 2] || urlParts[urlParts.length - 1]; 
                         const yearMatch = seasonPart.match(/(\\d{4}.\\d{4})/);
                         if (yearMatch) {
                              const years = yearMatch[1];
                              rankLink = candidates.find(a => a.innerText.includes(years));
                         }
                    }
                    
                    if (rankLink) return { found: true, href: rankLink.href, text: rankLink.innerText };
                    
                    return { found: false };
                }''')
                
                if sub_link['found']:
                    target_url = _archive_sub_link_for_season(
                        sub_link.get('href'), sub_link.get('text'), clean_season
                    )
                    if target_url is None:
                        raise RuntimeError(
                            "ranking sub-link season mismatch or malformed"
                        )
                    if target_url != url:
                        print(f"  Found sub-link to Rankings: {sub_link['text']} -> {target_url}")
                        await navigate_bwedl_async(
                            page, target_url, wait_until="networkidle"
                        )

                # Wait for tables
                try:
                    await page.wait_for_selector('table', timeout=5000)
                except PlaywrightTimeoutError:
                    pass
                
                tables_data = await page.evaluate(
                    ARCHIVE_RANKING_TABLE_EXTRACTOR_JS
                )
                
                print(f"  Found {len(tables_data)} league tables on {page.url}.")

                if not tables_data:
                    raise RuntimeError(
                        "table index unavailable: no recognized ranking tables"
                    )

                season_entries = []
                for table_index, table in enumerate(tables_data):
                    league = table.get('league') or 'unavailable'
                    try:
                        records = []
                        for row_index, row in enumerate(table['rows']):
                            try:
                                parsed_records = parse_archive_ranking_table(
                                    season=clean_season,
                                    league=table['league'],
                                    headers=table['headers'],
                                    rows=[row],
                                )
                                for record in parsed_records:
                                    player_id = record['id']
                                    record_season = record['season']
                                    segment = {
                                        key: value for key, value in record.items()
                                        if key not in {'id', 'season'}
                                    }
                                    segment_id = archive_segment_id(
                                        player_id, record_season, segment
                                    )
                                    provenance = (
                                        f"season {clean_season} url {page.url} "
                                        f"table {table_index} league {league} "
                                        f"row {row_index}"
                                    )
                                    previous = segment_provenance.get(segment_id)
                                    if previous is not None:
                                        raise ArchiveSegmentCollisionError(
                                            "archive segment identity collision: "
                                            f"current {provenance}; "
                                            f"previous {previous}"
                                        )
                                    segment_provenance[segment_id] = provenance
                                records.extend(parsed_records)
                            except ArchiveSegmentCollisionError:
                                raise
                            except Exception as error:
                                raise RuntimeError(
                                    f"league {league} row {row_index}: "
                                    f"{type(error).__name__}: {error}"
                                ) from error
                        if not records:
                            raise RuntimeError(
                                f"league {league}: "
                                "no recognized ranking records"
                            )
                    except ArchiveSegmentCollisionError:
                        raise
                    except Exception as error:
                        raise RuntimeError(
                            f"table {table_index} league {league}: "
                            f"{type(error).__name__}: {error}"
                        ) from error
                    season_entries.extend(records)

                if not season_entries:
                    raise RuntimeError(
                        "table indexes "
                        f"0-{len(tables_data) - 1}: "
                        "no recognized ranking records"
                    )

                all_entries.extend(season_entries)

            except ArchiveSegmentCollisionError:
                raise
            except Exception as error:
                failure_url = getattr(page, "url", url) or url
                contextual_error = RuntimeError(
                    f"season {clean_season} url {failure_url}: "
                    f"{type(error).__name__}: {error}"
                )
                failures.append(contextual_error)
                print(
                    f"  Error processing {clean_season} "
                    f"at {failure_url}"
                )

        if failures:
            details = "; ".join(str(error) for error in failures)
            raise RuntimeError(
                "archive scrape incomplete "
                f"({len(failures)} item failures): {details}"
            ) from failures[0]
        if not all_entries:
            raise RuntimeError("No recognized archive history records found")

        all_history = merge_archive_entries(all_entries)
        output_path = save_archive_data(all_history, output_dir)
        print(f"Archive data saved to {output_path}.")

    if diagnostics.error is not None:
        return 1
    return 0

def main(argv=None):
    args = parse_args(argv)
    return scraper_status(
        "archive_scraper", args.artifacts_dir,
        lambda: asyncio.run(scrape_archive(args.output_dir, args.artifacts_dir)),
    )

if __name__ == "__main__":
    raise SystemExit(main())


