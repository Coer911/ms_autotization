# FBS: опрос, очередь, статусы

Дата сверки 02.12.2026. Официальный docs.ozon.ru из этой среды не открылся. Коды статуса взяты из перечисления PostingStatus и PostingSubstatus (packify-org/marketplace_apis). Поля push сверены с зеркалом etozhearut/ozon-seller-api и github.com/diphantxm/ozon-api-client. Это не замена живой карточке кабинета.

Запись в МойСклад закрыта. TopSeller не отключается. Подписка Push не читается и не меняется. Контейнер хаба не меняется.

## Что работает сейчас

Наблюдение идёт опросом, команда явная:

```bash
python -m ozon_connect fbs-poll --account CCR --days 7
python -m ozon_connect fbs-report --account CCR
```

Метод только `POST /v4/posting/fbs/list`. `limit` 100, `sort_dir` ASC, курсор, период не длиннее 7 суток в одном запросе. `with.analytics_data`, `barcodes`, `financial_data`, `legal_info` выключены. Ответ v4 лежит в `postings`, `has_next`, `cursor` на верхнем уровне. Конверт `result`, как у v3, отвергается. `/v3/posting/fbs/list` и `/v3/posting/fbs/unfulfilled/list` не вызываются: v3 отключён 01.06.2026. Сборка, перевозка, остатки, цены и возвраты не вызываются.

`serve` базу не открывает. `OZON_FBS_ENABLED=1` фон не включает.

В строку попадают номер отправления, статус, подстатус, склад, даты отгрузки и передачи, id причины отмены без текста, тип отмены, признак отмены после отгрузки, строки `offer_id`, `sku`, количество, цена строкой и валюта. Имени покупателя, телефона, адреса и сырого JSON нет.

## Очередь и перезапуск

Файл `/data/ozon.sqlite3`, WAL. Состояние очереди `held`: факт сохранён и в МойСклад не отправлен.

Повтор того же снимка (тот же кабинет, номер, статус, состав, маршрут) вторую строку истории не создаёт. Смена статуса или маршрута создаёт новую строку.

Граница опроса (`fbs_poll_watermark`) двигается только после полного окна. Обрыв оставляет прогон `incomplete` и границу на месте. Следующая команда начинает на сутки раньше границы и идёт окнами по 7 суток до текущего момента, без дыры. Если простой длиннее года, команда останавливается и границу вперёд не ставит. Повтор уже записанных фактов на перекрытии считается дублем.

Устаревший статус снимок не затирает:

- более раннее время наблюдения остаётся в истории со значением `stale`;
- откат по ходу сборки (например `delivering` назад в `awaiting_packaging`) тоже `stale`;
- после исхода `delivered`, `cancelled` или `loss` другой исход становится `conflict`, снимок не меняется;
- неизвестный код не затирает известный.

Текущая строка для сборщика лежит в `fbs_postings`, отдельно по кабинету и номеру отправления. Два кабинета с одним номером не смешиваются.

## Кабинет, организация, проект, склад

На кабинет задаются `OZON_ACCOUNT_<ID>_ORGANIZATION`, `_PROJECT`, `_STORE`. Склад Ozon можно сопоставить со складом МойСклад: `_WAREHOUSE_STORES`, пары `id=название`. Эти имена копируются в строку отправления. Пока организация, проект или склад пустые, `route_ready=0`: будущий заказ создать нельзя, опрос при этом работает. UUID в МойСклад этот выпуск не ищет.

Статус логистики хаба `ПОДТВЕРЖДЕН / ОЖИДАЕТ СБОРКИ` для заказов Ozon не использовать: `logistics_sheet` включён и исключения Ozon у него нет. Этот выпуск правило хаба не меняет и заказы не создаёт.

## Доставлен и потеря

Когда Ozon отдаёт `delivered` или подстатус `posting_delivered`, `posting_received`, `posting_conditionally_delivered`, в снимке стоит обязательный будущий статус заказа `Доставлен`. Код его не ставит. В `config.yaml` у заказа покупателя такого имени нет, у отгрузки в тестовом двойнике оно есть. Перед первой записью статус надо завести в МойСклад и сверить имя. Доставка не выплата.

Потери в перечислении статусов FBS нет. `posting_returned_to_warehouse` это возврат на склад Ozon, не документ возврата и не потеря. `cancelled` и подстатус `posting_canceled` (одна l) это отмена, не потеря. Опрос сам потерю не ставит.

Отдельная отметка потери требует непустой комментарий: номер отправления, слова «На остаток не возвращать» и запрет затирать комментарий сотрудника. Без номера отметка не строится. На продаваемый остаток она не возвращает и в МойСклад не уходит. Команды для неё нет, чтобы потеря не ставилась в обход сигнала Ozon.

## Сверка с TopSeller

Сеть TopSeller не вызывается. Оператор кладёт файл одного кабинета, в каждой строке только `posting_number` и `status`:

```bash
python -m ozon_connect fbs-compare topseller.json --account CCR
```

Отчёт показывает номера только у нас, только в файле и расхождение статуса. Лишнее поле в файле команда отвергает и не печатает.

## Подстатусы, которые уже записаны в коде

`posting_acceptance_in_progress`, `posting_in_arbitration`, `posting_created`, `posting_in_carriage`, `posting_not_in_carriage`, `posting_registered`, `posting_transferring_to_delivery`, `posting_awaiting_passport_data`, `posting_awaiting_registration`, `posting_registration_error`, `posting_split_pending`, `posting_canceled`, `posting_in_client_arbitration`, `posting_delivered`, `posting_received`, `posting_conditionally_delivered`, `posting_in_courier_service`, `posting_in_pickup_point`, `posting_on_way_to_city`, `posting_on_way_to_pickup_point`, `posting_returned_to_warehouse`, `posting_transferred_to_courier_service`, `posting_driver_pick_up`, `posting_not_in_sort_center`, `sent_by_seller`.

Статусы: `acceptance_in_progress`, `arbitration`, `awaiting_approve`, `awaiting_deliver`, `awaiting_packaging`, `awaiting_registration`, `awaiting_verification`, `cancelled`, `cancelled_from_split_pending`, `client_arbitration`, `delivered`, `delivering`, `driver_pickup`, `not_accepted`, `sent_by_seller`.

Чужой код сохраняется и известный статус им не затирается. Разборщик push (`TYPE_NEW_POSTING`, `TYPE_POSTING_CANCELLED`, `TYPE_STATE_CHANGED`, `TYPE_CUTOFF_DATE_CHANGED`, `TYPE_DELIVERY_DATE_CHANGED`) готов и HTTP-маршрут не открывает. Чаты, цены, остатки и карточки товара из push не пишутся. Пока идёт сверка с TopSeller, источником заказов остаётся опрос.
