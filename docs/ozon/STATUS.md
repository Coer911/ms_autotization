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

## MVP: только CCR (RUBY вне скоупа)

На контейнере уже выставлены маршруты CCR (не секреты):

- `OZON_ACCOUNT_CCR_ORGANIZATION` = ИП Краснояров Данил Сергеевич
- `OZON_ACCOUNT_CCR_PROJECT` = OZON FBS CCR
- `OZON_ACCOUNT_CCR_STORE` = К 49 (СКЛАД ГОТОВАЯ ПРОДУКЦИЯ)
- `OZON_ACCOUNT_CCR_COUNTERPARTY` = ООО "ИНТЕРНЕТ РЕШЕНИЯ" ПЕРЕМЕЩНИЕ  $

`OZON_ACCOUNT_RUBY_*` на контейнере нет.  
`OZON_DRY_RUN=1`, `OZON_FBO_ENABLED=0`, `OZON_DATABASE_URL=sqlite+…/data/ozon.sqlite3`, `PORT=8080`.  
Пока секретов нет: `OZON_ACCOUNTS=` (пусто), `OZON_FBS_ENABLED=0`.  
Health: `/healthz` ok, `/readyz` ready (`dry_run=true`, `fbs_enabled=false`, `accounts=[]`).

## Что заполнить владельцу (3 секрета)

Не копировать токен из msgit. После заполнения всех трёх — одним разом:

| Переменная | Значение |
|---|---|
| `OZON_MOYSKLAD_TOKEN` | Отдельный сотрудник МС, только чтение |
| `OZON_ACCOUNT_CCR_CLIENT_ID` | Кабинет Ozon CCR |
| `OZON_ACCOUNT_CCR_API_KEY` | Кабинет Ozon CCR |
| `OZON_ACCOUNTS` | `CCR` |
| `OZON_FBS_ENABLED` | `1` |

## После появления ключей

Секреты владелец заполнил. На контейнере выставлено `OZON_ACCOUNTS=CCR`, `OZON_FBS_ENABLED=1`, `OZON_DRY_RUN=1`.  
Первый `import` упал: `unable to open database file` — volume `/data` без прав для uid 10001.  
Фикс в образе: `ozon_connect/entrypoint.sh` (chown `/data` → ozon). Нужна пересборка контейнера и повторный прогон.

1. Пересобрать `ozon-connect` с новым образом  
2. `import` + `report` только по CCR  
3. `fbs-poll` / `fbs-reconcile` / `fbs-report` / `fbs-plan`  
4. Сверка артикулов и отчёт о расхождениях  
5. Пилот записи — только после отдельного разрешения

Mac self-hosted worker для Dockhost CLI сейчас offline — после `agent worker start` добьём live-прогон.

TopSeller не отключать. Push не менять. Запись в МойСклад запрещена. Merge без разрешения не выполнять.
