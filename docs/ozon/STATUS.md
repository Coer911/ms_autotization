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

## Блокер Dockhost

Создать контейнер `ozon-connect` через API/панель **не удалось из этой сессии**: в секретах Cloud Agent нет `DOCKHOST_API_TOKEN` (и при необходимости UUID проекта).  
Нужно: токен из личного кабинета Dockhost → `Authorization: Bearer …` к `https://api.dockhost.io/v1`, проект где уже крутится `moysklad-hub`. Существующий контейнер хаба не менять. Новый проект Dockhost не создавать.

Параметры контейнера — `docs/ozon/DEPLOY.md`.

## Что заполнить владельцу (секреты только в панели)

### Чтобы поднять контейнер без ключей Ozon (healthz)

| Переменная | Значение |
|---|---|
| `OZON_DRY_RUN` | `1` |
| `OZON_FBS_ENABLED` | `0` |
| `OZON_FBO_ENABLED` | `0` |
| `OZON_DATABASE_URL` | `sqlite+aiosqlite:////data/ozon.sqlite3` |
| `PORT` | `8080` |
| `OZON_ACCOUNTS` | пусто |

### Для живого import / FBS (после старта)

| Переменная | Назначение |
|---|---|
| `OZON_MOYSKLAD_TOKEN` | Отдельный сотрудник МС, только чтение. Не токен `moysklad-hub` |
| `OZON_ACCOUNT_CCR_CLIENT_ID` / `OZON_ACCOUNT_CCR_API_KEY` | Кабинет Ozon CCR |
| `OZON_ACCOUNT_RUBY_CLIENT_ID` / `OZON_ACCOUNT_RUBY_API_KEY` | Кабинет Ozon RUBY |
| `OZON_ACCOUNTS` | `CCR,RUBY` (только когда все четыре секрета заданы) |
| `OZON_FBS_ENABLED` | `1` для круглосуточного опроса в `serve` |

Маршрут (не секреты, уже из аудита) — см. `.env.ozon.example` и `TOPSELLER_AUDIT.md`.

## После появления ключей

1. `import` + `report` по CCR и RUBY  
2. `fbs-poll` / `fbs-reconcile` / `fbs-report` / `fbs-plan`  
3. Сверка артикулов и отчёт о расхождениях  
4. Пилот записи — только после отдельного разрешения

TopSeller не отключать. Push не менять. Запись в МойСклад запрещена.
