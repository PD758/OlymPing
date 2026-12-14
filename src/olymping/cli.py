from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from olymping.config import Settings
from olymping.services.backups import sqlite_path
from olymping.services.runtime_health import check_runtime_health


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="olymping")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("bot", help="run the Telegram bot")
    import_parser = subparsers.add_parser("import-data", help="import YAML calendar data")
    import_parser.add_argument("path", nargs="?", type=Path)
    subparsers.add_parser("sync-ctftime", help="synchronize upcoming CTFtime events")
    subparsers.add_parser("db-upgrade", help="apply database migrations")
    subparsers.add_parser("doctor", help="validate configuration, data and database")
    health = subparsers.add_parser("healthcheck", help="check database and running bot workers")
    health.add_argument("--database-only", action="store_true", help="check an offline database")
    news = subparsers.add_parser("vos-news", help="list recent news from vos.olimpiada.ru")
    news.add_argument(
        "--since",
        type=date.fromisoformat,
        help="first publication date, YYYY-MM-DD (default: 7 days ago)",
    )
    news.add_argument("--grep", help="keep news whose title or text contains this substring")
    news.add_argument("--full", action="store_true", help="print the text of each news item")
    news.add_argument(
        "--seen",
        type=Path,
        metavar="FILE",
        help="skip news whose ids are listed in FILE and append the ids printed now",
    )
    return parser


def _read_seen_ids(path: Path) -> set[int]:
    if not path.exists():
        return set()
    return {int(line) for line in path.read_text().split() if line.isdigit()}


async def _print_vos_news(
    since: date, pattern: str | None, full: bool, seen_path: Path | None = None
) -> None:
    import httpx

    from olymping.services.vos_news import fetch_vos_news

    logging.getLogger("httpx").setLevel(logging.WARNING)
    async with httpx.AsyncClient(timeout=httpx.Timeout(30)) as client:
        items = await fetch_vos_news(client, since=since)
    if pattern:
        needle = pattern.casefold()
        items = [i for i in items if needle in i.title.casefold() or needle in i.text.casefold()]
    # Ids follow draft creation, not publication, so a late-published draft can carry an
    # older id than news already read: track the set of seen ids, not the largest one.
    seen: set[int] = _read_seen_ids(seen_path) if seen_path else set()
    items = [item for item in items if item.id not in seen]
    for item in items:
        print(f"{item.published_at:%Y-%m-%d %H:%M}  #{item.id}  {item.title}\n    {item.url}")
        if full and item.text:
            print("    " + item.text.replace("\n", "\n    ") + "\n")
    suffix = " not seen before" if seen_path else ""
    print(f"{len(items)} news since {since.isoformat()}{suffix}")
    if seen_path and items:
        with seen_path.open("a") as handle:
            handle.writelines(f"{item.id}\n" for item in reversed(items))


async def _with_database(settings: Settings, command: str, path: Path | None = None) -> None:
    if command == "healthcheck":
        # A health probe must not load Telegram models or the ORM every minute.
        uri = sqlite_path(settings.database_url).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as connection:
            connection.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            connection.execute("SELECT 1").fetchone()
        print("OK")
        return

    from sqlalchemy import text

    from olymping.db import create_engine, create_session_factory, upgrade_schema
    from olymping.services.ctftime import sync_ctftime
    from olymping.services.importer import (
        calendar_paths,
        import_data_directory,
        load_calendar_document,
    )
    from olymping.services.users import ensure_admin_profile

    await upgrade_schema(settings.database_url)
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            if settings.owner_telegram_id > 0:
                await ensure_admin_profile(session, settings.owner_telegram_id, settings.timezone)
            if command == "db-upgrade":
                print("Database is at the latest revision")
            elif command == "import-data":
                summary = await import_data_directory(session, path or settings.data_dir)
                from olymping.services.availability import queue_open_event_notices

                await queue_open_event_notices(session, event_ids=summary.changed_event_ids)
                print(summary)
            elif command == "sync-ctftime":
                summary = await sync_ctftime(
                    session,
                    base_url=settings.ctftime_base_url,
                    lookahead_days=settings.ctftime_lookahead_days,
                )
                print(summary)
            elif command == "doctor":
                for file_path in calendar_paths(settings.data_dir):
                    load_calendar_document(file_path)
                await session.execute(text("SELECT 1"))
                print(
                    f"OK: timezone={settings.timezone}, data={settings.data_dir}, "
                    "database reachable"
                )
            await session.commit()
    finally:
        await engine.dispose()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    settings = Settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    command = args.command or "bot"
    if command == "bot":
        from olymping.bot import run_bot

        asyncio.run(run_bot(settings))
    elif command == "vos-news":
        since = args.since or (datetime.now(settings.tz).date() - timedelta(days=7))
        asyncio.run(_print_vos_news(since, args.grep, args.full, args.seen))
    else:
        asyncio.run(_with_database(settings, command, getattr(args, "path", None)))
        if command == "healthcheck" and not args.database_only:
            health = asyncio.run(check_runtime_health(settings))
            if not health.healthy:
                parser.exit(1, f"Unhealthy: {health.reason}\n")
