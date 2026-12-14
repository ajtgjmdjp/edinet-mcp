"""Command-line interface for edinet-mcp.

Provides seven commands:
- ``edinet-mcp search``: Search for companies
- ``edinet-mcp statements``: Fetch financial statements
- ``edinet-mcp screen``: Screen and compare financial metrics
- ``edinet-mcp diff``: Compare financial statements across two periods
- ``edinet-mcp narrative``: Fetch qualitative narrative sections (事業等のリスク, MD&A)
- ``edinet-mcp test``: Test API key and connectivity
- ``edinet-mcp serve``: Start the MCP server
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import TYPE_CHECKING, Any, Literal, cast

import click

from edinet_mcp._narrative import NARRATIVE_SECTIONS

if TYPE_CHECKING:
    from types import FrameType

    from edinet_mcp._diff import DiffResult
    from edinet_mcp.models import Company, FinancialStatement, NarrativeSection
from loguru import logger


class _InterceptHandler(logging.Handler):
    """Route stdlib logging through loguru for unified formatting."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno  # type: ignore[assignment]
        # Walk up the stack to find the actual caller (not logging internals)
        frame: FrameType | None = logging.currentframe()
        depth = 0
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging.")
def cli(verbose: bool) -> None:
    """EDINET financial data tools and MCP server."""
    level = "DEBUG" if verbose else "INFO"
    logger.remove()
    logger.add(sys.stderr, level=level, format="{time:HH:mm:ss} | {level:<7} | {message}")
    # Intercept stdlib logging from library modules into loguru
    logging.basicConfig(handlers=[_InterceptHandler()], level=level, force=True)


@cli.command()
@click.argument("query")
@click.option("--limit", "-n", default=10, help="Max results to show.")
@click.option("--json-output", "-j", "as_json", is_flag=True, help="Output as JSON.")
def search(query: str, limit: int, as_json: bool) -> None:
    """Search for companies by name, ticker, or EDINET code.

    Examples:

        edinet-mcp search トヨタ

        edinet-mcp search 7203

        edinet-mcp search E02144 --json-output
    """
    from edinet_mcp.client import EdinetClient

    async def _run() -> list[Company]:
        async with EdinetClient() as client:
            return await client.search_companies(query)

    companies = asyncio.run(_run())[:limit]

    if as_json:
        click.echo(json.dumps([c.model_dump() for c in companies], ensure_ascii=False, indent=2))
        return

    if not companies:
        click.echo(f"No companies found for '{query}'")
        return

    for c in companies:
        ticker = c.ticker or "----"
        click.echo(f"  {c.edinet_code}  {ticker:>6}  {c.name}")


@cli.command()
@click.option("--edinet-code", "-c", required=True, help="EDINET code (e.g. E02144).")
@click.option(
    "--period",
    "-p",
    default=None,
    help="Filing year / 提出年 (e.g. 2025 for FY2024 of March-closing companies).",
)
@click.option("--doc-type", "-t", default="annual_report", help="Document type.")
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["table", "json", "csv"]),
    default="table",
    help="Output format.",
)
@click.option(
    "--statement",
    "-s",
    default="income_statement",
    type=click.Choice(["balance_sheet", "income_statement", "cash_flow_statement", "summary"]),
    help="Which statement to display.",
)
def statements(
    edinet_code: str,
    period: str | None,
    doc_type: str,
    fmt: str,
    statement: str,
) -> None:
    """Fetch and display financial statements for a company.

    Examples:

        edinet-mcp statements -c E02144 -p 2024

        edinet-mcp statements -c E02144 -s balance_sheet --format json
    """
    from edinet_mcp.client import EdinetClient

    async def _run() -> FinancialStatement:
        async with EdinetClient() as client:
            return await client.get_financial_statements(
                edinet_code=edinet_code,
                doc_type=doc_type,
                period=period,
            )

    try:
        stmt = asyncio.run(_run())
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    data = stmt.all_statements.get(statement)
    if not data:
        click.echo(f"No {statement} data found in the filing.", err=True)
        sys.exit(1)

    click.echo(
        f"Filing: {stmt.filing.doc_id} | {stmt.filing.description} | "
        f"Standard: {stmt.accounting_standard.value}"
    )
    click.echo(f"Statement: {statement} ({len(data)} rows)\n")

    if fmt == "json":
        click.echo(json.dumps(data.to_dicts(), ensure_ascii=False, indent=2))
    elif fmt == "csv":
        import csv
        import io

        if not data.items:
            return
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=list(data.items[0].keys()))
        writer.writeheader()
        writer.writerows(data.items)
        click.echo(output.getvalue())
    else:
        # Table format using Polars' built-in pretty printing
        df = data.to_polars()
        click.echo(str(df))


@cli.command()
@click.argument("edinet_codes", nargs=-1, required=True)
@click.option("--sort-by", default=None, help="Metric to sort by (e.g. ROE, 営業利益率).")
@click.option("--sort-desc/--sort-asc", default=True, help="Sort direction (default: descending).")
@click.option(
    "--period",
    "-p",
    default=None,
    help="Filing year / 提出年 (e.g. 2025 for FY2024 of March-closing companies).",
)
@click.option("--doc-type", "-t", default="annual_report", help="Document type.")
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["table", "json"]),
    default="table",
    help="Output format.",
)
def screen(
    edinet_codes: tuple[str, ...],
    sort_by: str | None,
    sort_desc: bool,
    period: str | None,
    doc_type: str,
    fmt: str,
) -> None:
    """Screen and compare financial metrics across multiple companies.

    Examples:

        edinet-mcp screen E02144 E01777 E02529

        edinet-mcp screen E02144 E01777 --sort-by ROE

        edinet-mcp screen E02144 E01777 --format json
    """
    from edinet_mcp._screening import screen_companies as _screen_companies
    from edinet_mcp.client import EdinetClient

    async def _run() -> dict[str, Any]:
        async with EdinetClient() as client:
            return await _screen_companies(
                client,
                list(edinet_codes),
                period=period,
                doc_type=doc_type,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )

    try:
        result = asyncio.run(_run())
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if fmt == "json":
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    _display_screen_results(result)


def _format_screen_table(results: list[dict[str, Any]]) -> list[str]:
    """Build table lines (header + rows) for screening results."""
    metric_categories = ("profitability", "stability", "efficiency", "growth")
    metric_keys: list[str] = []
    for cat in metric_categories:
        cat_data = results[0].get(cat)
        if isinstance(cat_data, dict):
            metric_keys.extend(cat_data.keys())

    header = f"{'EDINET':>8}  {'Company':<20}"
    for key in metric_keys:
        header += f"  {key:>10}"

    lines = [header, "-" * len(header)]
    for row in results:
        name = row.get("company_name", "")
        if len(name) > 20:
            name = name[:18] + ".."
        line = f"{row['edinet_code']:>8}  {name:<20}"
        for key in metric_keys:
            val = ""
            for cat in metric_categories:
                cat_data = row.get(cat)
                if isinstance(cat_data, dict) and key in cat_data:
                    val = str(cat_data[key])
                    break
            line += f"  {val:>10}"
        lines.append(line)
    return lines


def _display_screen_results(result: dict[str, Any]) -> None:
    """Format and display screening results as a table."""
    results = result["results"]
    errors = result["errors"]

    if not results and errors:
        for err in errors:
            click.echo(f"  [ERROR] {err['edinet_code']}: {err['error']}", err=True)
        sys.exit(1)

    if not results:
        click.echo("No results.")
        return

    click.echo(f"Screening: {result['count']} companies\n")
    for line in _format_screen_table(results):
        click.echo(line)

    if errors:
        click.echo("")
        for err in errors:
            click.echo(f"  [ERROR] {err['edinet_code']}: {err['error']}", err=True)


def _display_diff_table(result: DiffResult) -> None:
    """Render diff results as a formatted table."""
    click.echo(
        f"Diff: {result['company_name']} ({result['edinet_code']})\n"
        f"Periods: {result['period1']} → {result['period2']} | "
        f"Standard: {result['accounting_standard']}\n"
    )

    diffs = result["diffs"]
    if not diffs:
        click.echo("No differences found.")
        return

    # Group by statement type
    for stmt_type in ("income_statement", "balance_sheet", "cash_flow_statement"):
        stmt_diffs = [d for d in diffs if d["statement"] == stmt_type]
        if not stmt_diffs:
            continue

        label = stmt_type.replace("_", " ").title()
        click.echo(f"--- {label} ({len(stmt_diffs)} items) ---")
        click.echo(
            f"  {'科目':<24}  {result['period1']:>14}  {result['period2']:>14}"
            f"  {'増減額':>14}  {'増減率':>8}"
        )
        click.echo("  " + "-" * 80)

        for d in stmt_diffs:
            p1 = d["period1_value"]
            p2 = d["period2_value"]
            v1 = f"{p1:>14,.0f}" if p1 is not None else f"{'---':>14}"
            v2 = f"{p2:>14,.0f}" if p2 is not None else f"{'---':>14}"
            chg = f"{d['増減額']:>14,.0f}" if d["増減額"] is not None else f"{'---':>14}"
            rate = f"{d['増減率']:>8}" if d["増減率"] is not None else f"{'---':>8}"
            name = d["科目"]
            if len(name) > 24:
                name = name[:22] + ".."
            click.echo(f"  {name:<24}  {v1}  {v2}  {chg}  {rate}")

        click.echo()

    # Summary
    summary = result["summary"]
    click.echo(
        f"Summary: {summary['total_items']} items | "
        f"↑{summary['increased']} increased | ↓{summary['decreased']} decreased | "
        f"→{summary['unchanged']} unchanged"
    )


@cli.command("diff")
@click.option("--edinet-code", "-c", required=True, help="EDINET code (e.g. E02144).")
@click.option("--period1", "-p1", required=True, help="First period year (e.g. 2023).")
@click.option("--period2", "-p2", required=True, help="Second period year (e.g. 2024).")
@click.option("--doc-type", "-t", default="annual_report", help="Document type.")
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["table", "json"]),
    default="table",
    help="Output format.",
)
def diff(
    edinet_code: str,
    period1: str,
    period2: str,
    doc_type: str,
    fmt: str,
) -> None:
    """Compare financial statements across two periods (xbrl-diff).

    Shows changes (増減額) and growth rates (増減率) for each line item.

    Examples:

        edinet-mcp diff -c E02144 -p1 2023 -p2 2024

        edinet-mcp diff -c E02144 -p1 2023 -p2 2024 --format json
    """
    from edinet_mcp._diff import diff_statements
    from edinet_mcp.client import EdinetClient

    async def _run() -> DiffResult:
        async with EdinetClient() as client:
            return await diff_statements(
                client,
                edinet_code=edinet_code,
                period1=period1,
                period2=period2,
                doc_type=doc_type,
            )

    try:
        result = asyncio.run(_run())
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if fmt == "json":
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    _display_diff_table(result)


@cli.command()
@click.option("--edinet-code", "-c", required=True, help="EDINET code (e.g. E02144).")
@click.option(
    "--section",
    "-s",
    required=True,
    type=click.Choice(sorted(NARRATIVE_SECTIONS)),
    help="Narrative section to fetch.",
)
@click.option(
    "--period",
    "-p",
    default=None,
    help="Filing year / 提出年 (e.g. 2025 for FY2024 of March-closing companies).",
)
@click.option("--json-output", "-j", "as_json", is_flag=True, help="Output as JSON.")
def narrative(edinet_code: str, section: str, period: str | None, as_json: bool) -> None:
    """Fetch a qualitative narrative section from an annual report.

    Sections include business_risks (事業等のリスク), mdna (MD&A),
    business_policy (経営方針), description_of_business,
    corporate_governance, and research_and_development.

    Examples:

        edinet-mcp narrative -c E02144 -s business_risks

        edinet-mcp narrative -c E02144 -s mdna -p 2025 --json-output
    """
    import httpx

    from edinet_mcp.client import EdinetAPIError, EdinetClient

    async def _run() -> NarrativeSection | None:
        async with EdinetClient() as client:
            return await client.get_narrative(edinet_code, section, period=period)

    try:
        result = asyncio.run(_run())
    except (ValueError, EdinetAPIError, httpx.HTTPError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if result is None:
        click.echo(f"No {section} section found in the filing.", err=True)
        sys.exit(1)

    if as_json:
        click.echo(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return

    click.echo(
        f"Filing: {result.doc_id} | Filed: {result.filing_date} | Section: {result.section}\n"
    )
    click.echo(result.text)


def _check_api_key() -> bool:
    """Check that EDINET_API_KEY is set. Returns True on success."""
    import os

    api_key = os.environ.get("EDINET_API_KEY", "")
    if not api_key:
        click.echo("[FAIL] EDINET_API_KEY is not set", err=True)
        click.echo(
            "  Set it with: export EDINET_API_KEY=your_key_here",
            err=True,
        )
        return False
    click.echo(f"[OK]   EDINET_API_KEY is set ({api_key[:4]}...{api_key[-2:]})")
    return True


def _check_cache_status() -> bool:
    """Report cache directory status. Always returns True."""
    from edinet_mcp._config import get_settings

    settings = get_settings()
    cache_dir = settings.cache_dir
    if cache_dir.exists():
        cache_files = [f for f in cache_dir.rglob("*") if f.is_file()]
        cache_bytes = sum(f.stat().st_size for f in cache_files)
        cache_mb = cache_bytes / 1024 / 1024
        click.echo(f"[OK]   Cache: {cache_dir} ({len(cache_files)} files, {cache_mb:.1f} MB)")
    else:
        click.echo(f"[INFO] Cache: {cache_dir} (not created yet)")
    return True


def _test_api_connectivity() -> bool:
    """Test API connectivity with a lightweight query. Returns True on success."""
    click.echo("\nTesting API connectivity...")

    from edinet_mcp.client import EdinetClient

    async def _test() -> str:
        async with EdinetClient() as client:
            companies = await client.search_companies("トヨタ")
            if companies:
                return f"Found {len(companies)} results (e.g. {companies[0].name})"
            return "API responded but no results for test query"

    try:
        result = asyncio.run(_test())
        click.echo(f"[OK]   {result}")
    except Exception as e:  # Broad catch: top-level CLI handler for any runtime failure
        click.echo(f"[FAIL] API error: {e}", err=True)
        return False
    return True


@cli.command("test")
def test_connection() -> None:
    """Test API key and connectivity to EDINET.

    Verifies that your EDINET_API_KEY is set and working by making
    a lightweight API call. Also checks cache directory status.

    Examples:

        edinet-mcp test
    """
    from edinet_mcp import __version__

    click.echo(f"edinet-mcp v{__version__}\n")

    if not _check_api_key():
        sys.exit(1)
    _check_cache_status()
    if not _test_api_connectivity():
        sys.exit(1)

    click.echo("\nAll checks passed.")


@cli.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "sse"]),
    default="stdio",
    help="MCP transport protocol.",
)
def serve(transport: str) -> None:
    """Start the EDINET MCP server.

    For Claude Desktop, add this to your config:

        {"mcpServers": {"edinet": {"command": "uvx", "args": ["edinet-mcp", "serve"]}}}
    """
    from edinet_mcp.server import mcp

    logger.info(f"Starting EDINET MCP server ({transport} transport)")
    mcp.run(transport=cast('Literal["stdio", "sse"]', transport))
