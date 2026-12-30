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

## API Dockhost (если есть токен)

Базовый URL: `https://api.dockhost.io/v1`. Заголовок: `Authorization: Bearer <DOCKHOST_API_TOKEN>`.  
Токен и UUID проекта — только в секретах окружения/панели, не в git и не в чат.

Порядок (существующий `moysklad-hub` не трогать):

1. `GET /v1/projects` — найти проект MS Automation, запомнить `projectId`.
2. `POST /v1/project/{projectId}/volume` — диск `ozon-connect-data`, `size: "5GiB"`, `type: "ssd"`, `mode: "rwo"`.
3. `POST /v1/project/{projectId}/repository` — имя `ozon-connect`, url репозитория, `branch: cursor/ozon-connect-readonly-d645` (пока PR не влит), `dockerFile: ozon_connect/Dockerfile`, `dockerContext: .`, `cpu: 1`, `cpuFraction: 100`, `memory: 1073741824`. Без `dockerArgs` с секретами.
4. Дождаться сборки / `POST /v1/repository/{id}/build`.
5. `POST /v1/project/{projectId}/container` — имя `ozon-connect`, image из собранного репозитория, `replicas: 1`, `cpu: 1`, `cpuFraction: 100`, `memory: 1073741824`, `ports: ["8080/TCP"]`, `volumes: [{name: ozon-connect-data, mountPath: /data}]`, переменные из таблицы ниже (секреты пустые или уже подставленные в панели).

Без `DOCKHOST_API_TOKEN` агент контейнер создать не может — только инструкция в панели по таблице выше.

## Переменные

Скопировать имена из `.env.ozon.example`. Секреты только в панели.

`OZON_ACCOUNTS=CCR` вместе с пустыми `OZON_ACCOUNT_CCR_CLIENT_ID` и `OZON_ACCOUNT_CCR_API_KEY` процесс не запускает. Пока ключей нет, оставьте `OZON_ACCOUNTS` пустым: поднимутся `/healthz` и `/readyz`. Имя кабинета, оба ключа Ozon и токен сотрудника МойСклад с правом чтения ставьте одним разом.

Маршрут кабинетов уже снят с TopSeller (`docs/ozon/TOPSELLER_AUDIT.md`). Пример имён — в `.env.ozon.example`. Пустой маршрут опрос не запрещает; для будущей записи нужны организация, проект и склад.

`OZON_DRY_RUN=1`, `OZON_FBO_ENABLED=0`. Пока ключей нет, `OZON_FBS_ENABLED=0`: процесс не ходит в API. Когда ключи кабинета заданы, поставьте `OZON_FBS_ENABLED=1`. Тогда `serve` каждые 5 минут читает заказы и незавершённые отправления, сверяет имена с МойСклад, если есть отдельный токен чтения, и обновляет `/data/ozon.sqlite3.bak`. Подписку Push это не меняет. В `/readyz` поле `observer` равно `fbs-5m`, а `database` остаётся `not_opened`: HTTP-обработчик файл не открывает.

Диск `ozon-connect-data` при монтировании в `/data` часто принадлежит root и затирает `chown` из Dockerfile. Образ стартует через `entrypoint.sh`: от root делает `chown ozon:ozon /data`, затем падает до uid 10001. Если после деплоя `import` пишет `unable to open database file`, пересоберите образ с этим entrypoint или временно выполните от root `chown -R 10001:10001 /data`.

## После старта

```bash
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
```

В `/readyz` ожидается `database=not_opened`, `external_writes=blocked`, `catalog_import=off`. POST на любой путь отвечает 405.

Дальше в консоли этого контейнера, не в контейнере хаба.  
`docker exec` / Dockhost console **не** вызывает ENTRYPOINT: команды запускайте через `/entrypoint.sh`, иначе процесс останется root и создаст sqlite от root, а `serve` (uid 10001) не сможет писать. Если всё же запустили без entrypoint, `Store` при старте от root сам делает `chown` файлов базы на 10001.

```bash
/entrypoint.sh python -m ozon_connect import --account CCR
/entrypoint.sh python -m ozon_connect report --account CCR
/entrypoint.sh python -m ozon_connect fbs-poll --account CCR --days 7
/entrypoint.sh python -m ozon_connect fbs-reconcile
/entrypoint.sh python -m ozon_connect fbs-report --account CCR
/entrypoint.sh python -m ozon_connect fbs-plan --account CCR
/entrypoint.sh python -m ozon_connect ms-check
/entrypoint.sh python -m ozon_connect backup
```

`import` нужен токен МойСклад и ключ Ozon. Он пишет только `/data/ozon.sqlite3`. `report` сеть не вызывает. `fbs-poll` один проход `POST /v4/posting/fbs/list` и при обрыве не двигает границу уже прочитанного. `fbs-reconcile` читает незавершённые по сроку сборки и эту границу не двигает. `fbs-plan` смотрит снимок и карту артикулов: готов ли заказ к будущей записи; POST в МойСклад не делает. `ms-check` только читает справочник. `backup` снимает копию уже существующего файла. Чеклист владельца: `docs/ozon/STATUS.md`.

## FBO (CCR)

Заказ покупателя на каждое отправление FBO. Склад `CCR FBO / склад для всех перемещений`, проект `OZON FBO CCR`, канал `FBO OZON CCR`; организация и контрагент из маршрута FBS.

Статусы posting-заказов FBO в справочнике: `Ожидает сборки  озон / фбо/` (два пробела), `Готов к отгрузке / ФБО /`, `Доставляется озон ФБО`, `ДОСТАВЛЕН / ОЗОН`, отмена `ОТМЕНЕН / ФБО`, возврат `ВОЗВРАТ / ФБО`. Статусы FBS (`НОВЫЙ ОЗОН / ФБС /`, `ДОСТАВЛЯЕТСЯ / ОЗОН`, `ОТМЕНЕН`) не используются. `ПОТЕРЯЛИ / ФБО /`, `ВОЗВРАЩЕН НА ПВЗ / ФБО` и `ВЫПОЛНЕН /FBO` ставит сотрудник: автоматика такой заказ не двигает. Другие имена задаются `OZON_FBO_STATE_*`.

1. Задать `OZON_ACCOUNT_CCR_FBO_PROJECT`, `OZON_ACCOUNT_CCR_FBO_STORE`, `OZON_ACCOUNT_CCR_FBO_SALES_CHANNEL`, `OZON_FBO_SINCE` (момент с поясом), `OZON_FBO_ENABLED=1`.
2. При `OZON_DRY_RUN=1` лог `serve` и команда `python -m ozon_connect fbo-run` показывают `dry_run create_order` / `create_demand` — в МойСклад ничего не уходит.
3. Боевой режим — `OZON_DRY_RUN=0`. `OZON_MOYSKLAD_TOKEN` тогда должен иметь право создавать заказы и отгрузки. Сухой прогон общий с FBS: снятие его включает и пилот FBS, если тот открыт флагами.

Отправления до `OZON_FBO_SINCE` не трогаются. `awaiting_packaging` ставит заказ в «Ожидает сборки», `awaiting_deliver` — в «Готов к отгрузке», без отгрузки. Отгрузка создаётся при `delivering` или `delivered`. Отмена до отгрузки снимает резерв и ставит `ОТМЕНЕН / ФБО`. Возврат на склад Ozon ставит `ВОЗВРАТ / ФБО` и остаётся в hold: проведённую отгрузку автоматика не снимает. Отмена после отгрузки и неизвестный статус остаются сотруднику.

Повторный проход документы не дублирует: свой заказ и отгрузка ищутся по `externalCode` `ozon-fbo-CCR-<номер>`. `fbo-run` параллельно с `serve` тоже безопасен: отправление ведёт один проход, второй получает `busy`. Чужой документ с тем же номером и контрагентом Ozon не меняется, второй заказ не создаётся. Обычный заказ с похожим номером и другим контрагентом отправлению не мешает. Если МойСклад отверг номер, отправление остаётся в `hold` `NAME_TAKEN` и пробуется снова.
