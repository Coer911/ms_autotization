"""Точка входа: serve | import | report | fbs-poll | fbs-plan | fbs-report | fbs-compare."""

from __future__ import annotations

import argparse
import logging
import sys

from ozon_connect.alerts import install_redaction
from ozon_connect.errors import OzonError
from ozon_connect.server import serve
from ozon_connect.settings import load_settings

log = logging.getLogger("ozon_connect")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ozon_connect")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve_parser = sub.add_parser("serve", help="слушать /healthz и /readyz")
    serve_parser.add_argument("--host", default="")
    import_parser = sub.add_parser("import", help="read-only сверка каталогов в свою SQLite")
    import_parser.add_argument("--account", default="", help="один кабинет; пусто — все из OZON_ACCOUNTS")
    report_parser = sub.add_parser("report", help="текстовый отчёт сохранённой карты, без внешних запросов")
    report_parser.add_argument("--account", default="")
    report_parser.add_argument("--limit", type=int, default=50)
    fbs_parser = sub.add_parser("fbs-poll", help="один проход POST /v4/posting/fbs/list в свою SQLite")
    fbs_parser.add_argument("--account", default="")
    fbs_parser.add_argument("--days", type=int, default=7)
    fbs_report = sub.add_parser("fbs-report", help="что уже лежит в очереди FBS, без внешних запросов")
    fbs_report.add_argument("--account", default="")
    fbs_report.add_argument("--limit", type=int, default=50)
    plan_parser = sub.add_parser(
        "fbs-plan",
        help="план будущей записи в МойСклад по снимку; POST не вызывается",
    )
    plan_parser.add_argument("--account", default="")
    apply_parser = sub.add_parser(
        "fbs-apply",
        help="провести пилотное отправление в МойСклад; без пилота POST не вызывается",
    )
    apply_parser.add_argument("--account", default="")
    loss_parser = sub.add_parser(
        "fbs-loss",
        help="сотрудник подтверждает потерю отправления; МойСклад правит fbs-apply",
    )
    loss_parser.add_argument("--account", required=True)
    loss_parser.add_argument("--posting", required=True)
    audit_parser = sub.add_parser(
        "fbs-ms-audit",
        help="только GET: форматы ответов МойСклад и момент отгрузки TopSeller",
    )
    audit_parser.add_argument("--account", default="")
    audit_parser.add_argument("--limit", type=int, default=40)
    costs_parser = sub.add_parser("fbs-costs", help="записать расходы Ozon в доп. поля заказа и накладные отгрузки")
    costs_parser.add_argument("--account", default="")
    sub.add_parser("fbs-cost-fields", help="создать в заказе поля расходов Ozon (права администратора)")
    compare_parser = sub.add_parser("fbs-compare", help="сверить снимок с файлом TopSeller, без сети")
    compare_parser.add_argument("file")
    compare_parser.add_argument("--account", default="")
    sub.add_parser("fbo-run", help="один проход FBO: чтение Ozon и заказ/отгрузка в МойСклад")
    sub.add_parser("fbs-reconcile", help="один проход незавершённых FBS по сроку сборки")
    sub.add_parser("ms-check", help="прочитать UUID организации, проекта, склада и статуса")
    sub.add_parser("backup", help="снять копию своей SQLite рядом с файлом базы")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    settings = load_settings()
    install_redaction(settings.secrets())
    if settings.fbo_enabled and not settings.fbo_since:
        log.warning("FBO включён, но OZON_FBO_SINCE пуст: отправления FBO в МойСклад не идут")
    if settings.fbs_enabled and args.cmd != "serve":
        log.info("FBS включён: serve опрашивает каждые 5 минут, эта команда подписку Push не меняет")
    try:
        return _dispatch(settings, args)
    except OzonError as error:
        print(str(error), file=sys.stderr)
        return 1


def _dispatch(settings, args) -> int:
    if args.cmd == "serve":
        log.info(
            "старт dry_run=%s writes=%s import=off accounts=%s",
            int(settings.dry_run),
            "pilot" if settings.external_writes_allowed else "blocked",
            ",".join(account.id for account in settings.accounts) or "-",
        )
        serve(settings, host=args.host or settings.host)
        return 0
    if args.cmd == "import":
        from ozon_connect.importer import run_import

        log.info("импорт кабинетов=%s", args.account or "все")
        return run_import(settings, account=args.account or None)
    if args.cmd == "report":
        from ozon_connect.report import run_report

        print(run_report(settings, account=args.account or None, limit=args.limit), end="")
        return 0
    if args.cmd == "fbo-run":
        from ozon_connect.fbo import run_fbo

        print(run_fbo(settings), end="")
        return 0
    if args.cmd == "fbs-poll":
        from ozon_connect.fbs_poll import run_poll

        print(run_poll(settings, account=args.account or None, days=args.days), end="")
        return 0
    if args.cmd == "fbs-report":
        from ozon_connect.report import run_fbs_report

        print(run_fbs_report(settings, account=args.account or None, limit=args.limit), end="")
        return 0
    if args.cmd == "fbs-plan":
        from ozon_connect.fbs_plan import run_plan

        print(run_plan(settings, account=args.account or None), end="")
        return 0
    if args.cmd == "fbs-apply":
        from ozon_connect.fbs_apply import run_apply

        print(run_apply(settings, account=args.account or None), end="")
        return 0
    if args.cmd == "fbs-loss":
        from ozon_connect.fbs_apply import mark_loss

        print(mark_loss(settings, args.account, args.posting), end="")
        return 0
    if args.cmd == "fbs-ms-audit":
        from ozon_connect.fbs_apply import run_ms_audit

        print(run_ms_audit(settings, account=args.account or None, limit=args.limit), end="")
        return 0
    if args.cmd == "fbs-costs":
        from ozon_connect.fbs_costs import run_costs

        print(run_costs(settings, account=args.account or None), end="")
        return 0
    if args.cmd == "fbs-cost-fields":
        from ozon_connect.fbs_costs import run_ensure_fields

        print(run_ensure_fields(settings), end="")
        return 0
    if args.cmd == "fbs-compare":
        from ozon_connect.report import load_compare_file, run_compare

        print(run_compare(settings, load_compare_file(args.file), account=args.account or None), end="")
        return 0
    if args.cmd == "fbs-reconcile":
        from datetime import UTC, datetime

        from ozon_connect.fbs_poll import reconcile_unfulfilled
        from ozon_connect.store import Store

        store = Store(settings.database_path)
        try:
            lines = [reconcile_unfulfilled(store, item, datetime.now(UTC)) for item in settings.accounts]
        finally:
            store.close()
        if not lines:
            raise OzonError("в OZON_ACCOUNTS нет кабинетов", "BAD_ACCOUNT")
        print("\n".join(lines) + "\n", end="")
        return 0
    if args.cmd == "ms-check":
        from datetime import UTC, datetime

        from ozon_connect.ms_check import check_directories
        from ozon_connect.store import Store

        store = Store(settings.database_path)
        try:
            print(check_directories(settings, store, datetime.now(UTC)) + "\n", end="")
        finally:
            store.close()
        return 0
    from ozon_connect.store import backup_file

    backup = settings.database_path.with_name(settings.database_path.name + ".bak")
    backup_file(settings.database_path, backup)
    print(f"копия базы: {backup.name}\n", end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
