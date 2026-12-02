"""Точка входа сервиса tbank-payments.

  python -m services.tbank_payments serve                    # цикл импорта + health-эндпоинты
  python -m services.tbank_payments import --from 2026-11-01 [--to 2026-12-01] [--account 40702...]
  python -m services.tbank_payments audit                    # отчёт по журналу и карантину

Ничего не пишет в МойСклад, пока TP_DRY_RUN=1 (по умолчанию именно так).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime

from .msops import MSSide
from .service import Service, serve
from .settings import Settings
from .storage import Storage
from .tbank import TBank


def _date(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC) if len(value) <= 10 \
        else datetime.fromisoformat(value).astimezone(UTC)


async def _import(settings: Settings, since: datetime, until: datetime | None,
                  accounts: list[str] | None) -> int:
    from hub.moysklad import MoySklad

    storage = await Storage.open(settings.database_url)
    async with TBank(settings.tbank_token, settings.tbank_base) as bank, \
            MoySklad(settings.ms_token, settings.ms_base, rps=settings.ms_rps) as ms_client:
        ms_side = MSSide(ms_client, settings.rules, dry_run=settings.dry_run)
        service = Service(settings, bank, ms_side, storage)
        report = await service.import_range(since, until, accounts)
        print(report.text(settings.dry_run))
        for item in report.journal:
            print(" ", "ЗАПИСЬ" if not item["dry_run"] else "dry-run", item["action"],
                  item.get("invoice") or item.get("id") or item["body"].get("name")
                  or item["body"].get("paymentPurpose", "")[:80])
        await storage.close()
    return 1 if report.errors else 0


async def _audit(settings: Settings) -> int:
    storage = await Storage.open(settings.database_url)
    stats = await storage.stats()
    print(f"Журнал: {stats['payments'] or 'пусто'}")
    rows = await storage.quarantine()
    if rows:
        print(f"\nКарантин ({len(rows)}):")
        for row in rows:
            print(f"  {row['date']} {row['id']} {row['amount_kop'] / 100:.2f} "
                  f"{row['cp_name'] or row['cp_inn']}: {row['detail']}")
    await storage.close()
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="tbank_payments")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="цикл импорта каждые TP_POLL_SECONDS + /healthz /readyz")
    p_import = sub.add_parser("import", help="разовый импорт за период (сухой прогон)")
    p_import.add_argument("--from", dest="since", required=True, type=_date)
    p_import.add_argument("--to", dest="until", type=_date)
    p_import.add_argument("--account", action="append", default=[])
    sub.add_parser("audit", help="отчёт по журналу и карантину")
    args = parser.parse_args()

    try:
        settings = Settings.from_env()
    except (ValueError, FileNotFoundError) as e:
        print(f"Конфигурация: {e}", file=sys.stderr)
        return 2

    if args.command == "serve":
        asyncio.run(serve(settings))
        return 0
    if args.command == "import":
        return asyncio.run(_import(settings, args.since, args.until, args.account or None))
    return asyncio.run(_audit(settings))


if __name__ == "__main__":
    sys.exit(main())
