# Ozon Connect: статус по issue #10

Дата: 15.12.2026 (Europe/Berlin). Запись в МойСклад закрыта.

## Готово в коде (PR #11)

- Отдельный пакет `ozon_connect/`, образ `ozon_connect/Dockerfile`
- Read-only импорт каталога и карта `offer_id` = `article`
- Опрос FBS / незавершённых → `/data/ozon.sqlite3`, backup
- `ms-check` читает UUID справочника, POST/PUT нет
- `fbs-plan` — план будущей записи по снимку, без сети и без POST
- Хаб, корневой Dockerfile и `logistics_sheet` не менялись

## Что нужно от владельца, чтобы двигаться дальше

1. Влить PR #11 (или подтвердить ветку) и создать контейнер `ozon-connect` на Dockhost — `docs/ozon/DEPLOY.md`. Существующий хаб не трогать.
2. Секреты только в панели: `OZON_ACCOUNT_CCR_CLIENT_ID`, `OZON_ACCOUNT_CCR_API_KEY`, `OZON_MOYSKLAD_TOKEN` (отдельный сотрудник, чтение).
3. Имена маршрута: `ORGANIZATION`, `PROJECT`, `STORE`, при необходимости `WAREHOUSE_STORES` и `COUNTERPARTY`.
4. Живая сверка TopSeller: в карточке МС заполнен `article`, а не только `code`.
5. Решение по `logistics_sheet`: исключить заказы Ozon или дать им другой стартовый статус. Иначе лист логистики заберёт их как обычные.
6. Завести/сверить статус заказа покупателя «Доставлен».

После этого: dry-run живого `import` + `fbs-poll` + `fbs-plan`, потом пилот создания `customerorder` только FBS.

## Команды после старта контейнера

```bash
python -m ozon_connect import --account CCR
python -m ozon_connect report --account CCR
python -m ozon_connect fbs-poll --account CCR --days 7
python -m ozon_connect fbs-reconcile
python -m ozon_connect ms-check
python -m ozon_connect fbs-plan --account CCR
```

`fbs-plan` печатает `candidate` / `blocked` / `skip`. `candidate` не означает разрешение на запись: код по-прежнему `external_writes=blocked`.
