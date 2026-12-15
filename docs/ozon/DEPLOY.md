# Второй контейнер Ozon Connect на Dockhost

Существующий контейнер `moysklad-hub` не перенастраивать. Корневой `Dockerfile`, `dockhost.yaml` и `config.yaml` относятся к нему. Этот контейнер рядом, со своей SQLite `/data/ozon.sqlite3`.

Живой Ozon и МойСклад из этой инструкции не вызываются. Запись в МойСклад в коде закрыта.

## Сборка

Dockhost описывает один `dockerFile` и один `dockerContext`. Именованного `--build-context hub=hub` в его API нет (`dockerArgs` там это build-args, пары имя и значение). Поэтому образ собирается из корня репозитория:

```bash
docker build -t ozon-connect -f ozon_connect/Dockerfile .
```

В контекст попадают только `hub/`, `config.yaml`, `requirements.txt` и `ozon_connect/`. Корневой `.dockerignore` снова исключает `.env`, `.env.*`, `*.sqlite3`, `*.db`, ключи `*.pem` и `*.key`. Образ хаба эти исключения не меняет: его Dockerfile копирует только `hub`, `config.yaml` и `requirements.txt`.

На этой машине Docker не стоял. Сборку выполняет CI, команда выше.

## Что создать в том же проекте Dockhost

Новое подключение репозитория, не правка текущего:

| Поле | Значение |
|---|---|
| Имя контейнера | `ozon-connect` |
| Репозиторий | `https://github.com/Coer911/ms_autotization.git` |
| Ветка | `cursor/ozon-connect-readonly-d645`, пока PR #11 не влит. После влития ветка `main` |
| dockerFile | `ozon_connect/Dockerfile` |
| dockerContext | `.` |
| Реплики | 1 |
| CPU | 1 |
| Доля CPU | `cpu_fraction` 100, если панель принимает 10, 20, 50 или 100. Хабу оставить его 20 |
| Память | 1 ГБ (`1GiB`) |
| Порт | 8080 |
| Диск | отдельный, 5 ГБ, точка монтирования `/data` |

Поля диска в опубликованном примере `dockhost.yaml` нет, размер задаётся в панели. Не монтировать сюда диск `moysklad-hub`: там `hub.sqlite3`. В `dockhost.yaml` хаба второй контейнер нарочно не добавлен, чтобы влитие PR не переключило рабочий контейнер.

## Переменные

Скопировать имена из `.env.ozon.example`. Секреты только в панели.

`OZON_ACCOUNTS=CCR` вместе с пустыми `OZON_ACCOUNT_CCR_CLIENT_ID` и `OZON_ACCOUNT_CCR_API_KEY` процесс не запускает. Пока ключей нет, оставьте `OZON_ACCOUNTS` пустым: поднимутся `/healthz` и `/readyz`. Имя CCR, оба ключа Ozon и токен сотрудника МойСклад с правом чтения ставьте одним разом.

Маршрут кабинета, когда будут известны точные названия в МойСклад:

```
OZON_ACCOUNT_CCR_ORGANIZATION=
OZON_ACCOUNT_CCR_PROJECT=
OZON_ACCOUNT_CCR_STORE=
OZON_ACCOUNT_CCR_WAREHOUSE_STORES=
```

Пустой маршрут опрос не запрещает. Строка без организации, проекта и склада помечается и для будущей записи не годится. Несколько складов: `id склада Ozon=название склада МойСклад`, пары через запятую. Запятая и `=` в названии склада не разбираются.

`OZON_DRY_RUN=1`, `OZON_FBO_ENABLED=0`. Пока ключей нет, `OZON_FBS_ENABLED=0`: процесс не ходит в API. Когда ключи кабинета заданы, поставьте `OZON_FBS_ENABLED=1`. Тогда `serve` каждые 5 минут читает заказы и незавершённые отправления, сверяет имена с МойСклад, если есть отдельный токен чтения, и обновляет `/data/ozon.sqlite3.bak`. Подписку Push это не меняет. В `/readyz` поле `observer` равно `fbs-5m`, а `database` остаётся `not_opened`: HTTP-обработчик файл не открывает.

## После старта

```bash
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
```

В `/readyz` ожидается `database=not_opened`, `external_writes=blocked`, `catalog_import=off`. POST на любой путь отвечает 405.

Дальше в консоли этого контейнера, не в контейнере хаба:

```bash
python -m ozon_connect import --account CCR
python -m ozon_connect report --account CCR
python -m ozon_connect fbs-poll --account CCR --days 7
python -m ozon_connect fbs-reconcile
python -m ozon_connect fbs-report --account CCR
python -m ozon_connect fbs-plan --account CCR
python -m ozon_connect ms-check
python -m ozon_connect backup
```

`import` нужен токен МойСклад и ключ Ozon. Он пишет только `/data/ozon.sqlite3`. `report` сеть не вызывает. `fbs-poll` один проход `POST /v4/posting/fbs/list` и при обрыве не двигает границу уже прочитанного. `fbs-reconcile` читает незавершённые по сроку сборки и эту границу не двигает. `fbs-plan` смотрит снимок и карту артикулов: готов ли заказ к будущей записи; POST в МойСклад не делает. `ms-check` только читает справочник. `backup` снимает копию уже существующего файла. Чеклист владельца: `docs/ozon/STATUS.md`.
