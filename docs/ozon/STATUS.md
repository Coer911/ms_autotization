# Ozon Connect: статус по issue #10

Дата: 15.12.2026 (Europe/Berlin). Запись в МойСклад закрыта. Merge не выполнять без разрешения.

## Готово в коде (PR #11)

- Отдельный пакет `ozon_connect/`, образ `ozon_connect/Dockerfile`
- Read-only импорт каталога и карта `offer_id` = `article`
- Опрос FBS / незавершённых → `/data/ozon.sqlite3`, backup
- `ms-check` читает UUID справочника, POST/PUT нет
- `fbs-plan` — план будущей записи по снимку, без сети и без POST
- Хаб, корневой Dockerfile и `logistics_sheet` не менялись
- Живой read-only аудит TopSeller CCR/RUBY: `docs/ozon/TOPSELLER_AUDIT.md`

## Dockhost — контейнер создан

Проект: `3fc7890b-6972-4262-bc01-38f65074d17f`  
Контейнер: [ozon-connect](https://my.dockhost.ru/project/3fc7890b-6972-4262-bc01-38f65074d17f/container/08e81ca5-61a5-4395-9aa4-77b1e9096348) (`08e81ca5-61a5-4395-9aa4-77b1e9096348`)  
Диск: `ozon-connect-data` 5 ГиБ → `/data`  
Ветка сборки: `cursor/ozon-connect-readonly-d645` @ `352ca63`  
`msgit` / `mssuka` не менялись.

Проверено через CLI: `/healthz` → ok; `/readyz` → ready, `dry_run=true`, `external_writes=blocked`, `accounts=[]`.  
Внешний домен для ozon-connect пока не вешали (только внутренний порт 8080).

## Что заполнить владельцу в панели ozon-connect (секреты)

Одним разом, не копировать токен из msgit:

| Переменная | Значение |
|---|---|
| `OZON_MOYSKLAD_TOKEN` | Отдельный сотрудник МС, только чтение |
| `OZON_ACCOUNT_CCR_CLIENT_ID` / `OZON_ACCOUNT_CCR_API_KEY` | Кабинет Ozon CCR |
| `OZON_ACCOUNT_RUBY_CLIENT_ID` / `OZON_ACCOUNT_RUBY_API_KEY` | Кабинет Ozon RUBY |
| `OZON_ACCOUNTS` | `CCR,RUBY` (только когда все ключи заданы) |
| `OZON_FBS_ENABLED` | `1` после ключей |

Уже стоят: `OZON_DRY_RUN=1`, `OZON_FBO_ENABLED=0`, `OZON_DATABASE_URL=sqlite+…/data/ozon.sqlite3`, `PORT=8080`.  
Маршрут (не секреты) — из `.env.ozon.example` / `TOPSELLER_AUDIT.md`.

## После появления ключей

1. `import` + `report` по CCR и RUBY  
2. `fbs-poll` / `fbs-reconcile` / `fbs-report` / `fbs-plan`  
3. Сверка артикулов и отчёт о расхождениях  
4. Пилот записи — только после отдельного разрешения

TopSeller не отключать. Push не менять. Запись в МойСклад запрещена. Merge без разрешения не выполнять.
