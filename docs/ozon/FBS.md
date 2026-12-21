# FBS: опрос, очередь, статусы

Дата сверки 02.12.2026. Коды статуса в коде взяты из PostingStatus и PostingSubstatus (packify-org/marketplace_apis). Методы незавершённых отправлений, возвратов и причин отмены сверены со снимком swagger Seller API от 18.10.2026. HTML docs.ozon.ru из этой среды не открывался, живой кабинет не вызывался. Поля push сверены с зеркалом etozhearut/ozon-seller-api и github.com/diphantxm/ozon-api-client.

Запись в МойСклад закрыта. TopSeller не отключается. Подписка Push не читается и не меняется. Контейнер хаба не меняется.

## Что работает сейчас

При `OZON_FBS_ENABLED=1` команда `serve` раз в 5 минут читает заказы и пишет только `/data/ozon.sqlite3`. Обработчик `/healthz` и `/readyz` базу не открывает. Флаг по умолчанию 0: без него контейнер API не вызывает. Подписка Push не читается и не меняется.

Ручной проход остаётся:

```bash
python -m ozon_connect fbs-poll --account CCR --days 7
python -m ozon_connect fbs-reconcile
python -m ozon_connect fbs-report --account CCR
python -m ozon_connect fbs-plan --account CCR
python -m ozon_connect fbs-apply --account CCR
python -m ozon_connect fbs-ms-audit --account CCR
```

`fbs-apply` проводит отправление так же, как TopSeller: заказ «НОВЫЙ ОЗОН / ФБС /» с резервом, отгрузка с тем же номером позже, при «ожидает отгрузки» статус «СОБРАН НА СКЛАДЕ / ОЖИДАЕТ ОТГРУЗКИ», остальные статусы после отгрузки. Чужой документ с этим номером не меняется.

Правила исполнителя:

- Отгрузка создаётся только при `delivering` или `delivered`. `awaiting_deliver` передачу товара не доказывает. Реальный момент отгрузки TopSeller проверяет `fbs-ms-audit`.
- Свой документ опознаётся по `externalCode` вида `ozon-<кабинет>-<номер>`. POST создания не повторяется вслепую: при обрыве или 5xx документ сначала ищется по `externalCode`.
- Одно отправление обрабатывает один исполнитель: аренда в `fbs_lease`, срок 10 минут.
- Перед записью снимок Ozon должен быть подтверждён опросом не позже 15 минут назад, а карта артикулов — не старше 24 часов. Иначе `snapshot_stale` или `mapping_stale`. Отправления старше окна опроса (7 суток), кроме незавершённых, свежими не становятся.
- Остаток проверяется по сумме количества на один товар МойСклад.
- Существующая своя отгрузка сверяется: проведена, связана с этим заказом, количество совпадает. Иначе hold и уведомление.
- Потеря: сотрудник подтверждает её командой `fbs-loss --account CCR --posting <номер>` (только своя SQLite). Затем `fbs-apply` дописывает обязательный текст в комментарий своего заказа, прежний текст сотрудника сохраняется. Снимок Ozon отметку не снимает.
- Нехватка остатка на К49 (единственный склад FBS, отгрузка в минус в МойСклад разрешена): заказ создаётся без резерва и одно уведомление STOCK; статусы и отгрузка идут как обычно, отгрузка уходит в минус. Резерв ставится на следующем проходе, когда остаток появился.
- TopSeller создал документ до нас или параллельно: свой резерв снимается, отправление уходит в hold.

Пока `OZON_DRY_RUN=1`, команда не вызывает POST и PUT. Запись открывается для одного кабинета: `OZON_DRY_RUN=0`, `OZON_PILOT_WRITE=1`, `OZON_PILOT_ACCOUNT`, `OZON_PILOT_TOPSELLER_PAUSED=1` и ровно одно из двух (обе сразу — ошибка запуска): `OZON_PILOT_POSTING` (один номер) или `OZON_WRITE_SINCE` (все отправления, принятые Ozon с этого момента, ISO с поясом, например `2026-12-21T00:00:00+03:00`). `OZON_PILOT_TOPSELLER_PAUSED=1` владелец ставит, только когда TopSeller по FBS выключен и сотрудники не вводят эти заказы вручную: чужой заказ без номера отправления в имени ozon-connect не опознаёт. Договор и канал продаж: `OZON_ACCOUNT_<ID>_CONTRACT`, `OZON_ACCOUNT_<ID>_SALES_CHANNEL`. Уведомление: `OZON_ALERT_TELEGRAM_TOKEN` и `OZON_ALERT_TELEGRAM_CHAT`, оба пустые по умолчанию. Секреты в журнале и traceback маскируются. При открытой записи `serve` сам перечитывает карту артикулов кабинета раз в 12 часов (после сбоя не чаще раза в 30 минут): по карте старше суток исполнитель не пишет.

`fbs-ms-audit` делает только GET: проверяет формы ответов МойСклад и сравнивает время создания отгрузок TopSeller с первым наблюдением статусов Ozon.

`fbs-plan` не ходит в сеть и не пишет в МойСклад. Показывает, каким отправлениям хватает маршрута, UUID справочника и `matched`-связей по строкам.

Опрос новых отправлений: `POST /v4/posting/fbs/list`. `limit` 100, `sort_dir` ASC, курсор, период не длиннее 7 суток в одном запросе. `with.analytics_data`, `barcodes`, `financial_data`, `legal_info` выключены. Ответ v4 лежит в `postings`, `has_next`, `cursor` на верхнем уровне. Конверт `result`, как у v3, отвергается. `/v3/posting/fbs/list` и `/v3/posting/fbs/unfulfilled/list` не вызываются. Сборка, перевозка, остатки, цены и возвраты не вызываются.

В строку попадают номер отправления, статус, подстатус, склад, даты отгрузки и передачи, id причины отмены без текста, тип отмены, признак отмены после отгрузки, строки `offer_id`, `sku`, количество, цена строкой и валюта. Имени покупателя, телефона, адреса и сырого JSON нет.

## Очередь и перезапуск

Файл `/data/ozon.sqlite3`, WAL. Состояние очереди `held`: факт сохранён и в МойСклад не отправлен.

Повтор того же снимка (тот же кабинет, номер, статус, состав, маршрут) вторую строку истории не создаёт. Смена статуса или маршрута создаёт новую строку.

Граница опроса (`fbs_poll_watermark`) двигается только после полного окна. Обрыв оставляет прогон `incomplete` и границу на месте. Следующая команда начинает на сутки раньше границы и идёт окнами по 7 суток до текущего момента, без дыры. Если простой длиннее года, команда останавливается и границу вперёд не ставит. Повтор уже записанных фактов на перекрытии считается дублем.

Порядок статусов снимок не держит. Seller API граф переходов не публикует, поэтому реальный более поздний статус записывается, даже если он выглядит как откат или приходит после `delivered`.

- более раннее время наблюдения остаётся в истории со значением `stale` и снимок не двигает;
- то же время и другой статус — `conflict`: какое наблюдение позже, по часам не видно, снимок не двигается;
- смена только даты без статуса — `note`, известный статус не стирается.

Текущая строка для сборщика лежит в `fbs_postings`, отдельно по кабинету и номеру отправления. Два кабинета с одним номером не смешиваются.

## Кабинет, организация, проект, склад

На кабинет задаются `OZON_ACCOUNT_<ID>_ORGANIZATION`, `_PROJECT`, `_STORE`. Склад Ozon можно сопоставить со складом МойСклад: `_WAREHOUSE_STORES`, пары `id=название`. Эти имена копируются в строку отправления. Пока организация, проект или склад пустые, `route_ready=0`: будущий заказ создать нельзя, опрос при этом работает.

Если задан `OZON_MOYSKLAD_TOKEN`, цикл и команда `ms-check` читают организацию, проект, склад и статус заказа покупателя `ДОСТАВЛЕН / ОЗОН`. Ищется одно точное совпадение имени. UUID пишется в `ms_directory` только тогда. Ноль или несколько совпадений дают `missing` или `ambiguous` и пустой UUID. Регистр не приводится. POST и PUT в МойСклад не вызываются. Токен хаба не читается. Без токена строка отчёта говорит, что сверки не было.

Статус логистики хаба `ПОДТВЕРЖДЕН / ОЖИДАЕТ СБОРКИ` для заказов Ozon не использовать: `logistics_sheet` включён на `customerorder` и исключения Ozon у него нет. Этот выпуск правило хаба не меняет и заказы не создаёт, поэтому в лист сейчас ничего не попадает.

## Доставлен и потеря

Когда Ozon отдаёт `delivered` или подстатус `posting_delivered`, `posting_received`, `posting_conditionally_delivered`, в снимке стоит обязательный будущий статус заказа `ДОСТАВЛЕН / ОЗОН`. Код его не ставит. Это имя со справочника заказа покупателя, не общий `ДОСТАВЛЕН / ВЫПОЛНЕН` и не статус отгрузки. FBO в этом выпуске выключен, статус `ВЫПОЛНЕН / FBO` не ищется. Доставка не выплата.

Потери в статусах отправления FBS нет. `posting_returned_to_warehouse` это возврат на склад Ozon, не документ возврата и не потеря. `cancelled` и подстатус `posting_canceled` (одна l) это отмена, не потеря. Опрос сам потерю не ставит. Неизвестный код возврата потерей не считается.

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

Чужой код сохраняется. Более поздний реальный статус заменяет снимок. Разборщик push (`TYPE_NEW_POSTING`, `TYPE_POSTING_CANCELLED`, `TYPE_STATE_CHANGED`, `TYPE_CUTOFF_DATE_CHANGED`, `TYPE_DELIVERY_DATE_CHANGED`) готов и HTTP-маршрут не открывает. Чаты, цены, остатки и карточки товара из push не пишутся. Пока идёт сверка с TopSeller, источником заказов остаётся опрос.

## Незавершённые отправления

Отдельный проход, не окно по дате создания. Метод `POST /v4/posting/fbs/unfulfilled/list` (снимок Seller API от 18.10.2026, файл swagger sha256 `ef61016684019c711e701955c34b2640695f2fdfd0adcf6eb079a6897edf7ab1`). Живой кабинет не вызывался.

Фильтр только по времени сборки: `cutoff_from` и `cutoff_to`. Вместе с `delivering_date` метод отвечает ошибкой. Период не длиннее года, поэтому цикл берёт два окна: последние 364 суток и 30 суток вперёд. Срок сборки старше этого горизонта в сверку не входит. Дата создания заказа в запрос не передаётся, водяной знак опроса по созданию не двигается. Статусы в фильтр не подставляются: их задаёт сам метод. В описании метода перечислены `awaiting_registration`, `acceptance_in_progress`, `awaiting_approve`, `awaiting_packaging`, `awaiting_deliver`, `arbitration`, `client_arbitration`, `delivering`, `driver_pickup`, `cancelled`, `not_accepted`. `delivered` и `sent_by_seller` в этом списке нет, они есть у `/v4/posting/fbs/list`.

`v3` unfulfilled в описании метода отключается 31.08.2026. Сейчас 02.12.2026, вызывается только v4. Покупатель, адрес и имя товара из ответа не сохраняются.

## Возвраты, потери и причины отмены

Эти методы в пятиминутный цикл не входят. Отмена отправления и смена автоутилизации не вызываются.

`POST /v1/returns/list` отдаёт возвраты FBO и FBS. В фильтре можно передать только одно из полей `logistic_return_date`, `storage_tariffication_start_date`, `visual_status_change_moment`. Коды `visual_status_name` из описания фильтра: DisputeOpened, OnSellerApproval, ArrivedAtReturnPlace, OnSellerClarification, OnSellerClarificationAfterPartialCompensation, OfferedPartialCompensation, ReturnMoneyApproved, PartialCompensationReturned, CancelledDisputeNotOpen, Rejected, CrmRejected, Cancelled, Approved, ApprovedByOzon, ReceivedBySeller, MovingToSeller, ReturningToSellerByCourier, Utilizing, Utilized, MoneyReturned, PartialCompensationInProcess, DisputeYouOpened, CompensationRejected, DisputeOpening, CompensationOffered, WaitingCompensation, SendingError, CompensationRejectedBySla, CompensationRejectedBySeller, MovingToOzon, ReturnedToOzon, MoneyReturnedBySystem, WaitingShipment. В enum фильтра отчёта возвратов есть ещё ReturnCompensated, в описании фильтра списка его нет. Utilizing и Utilized относятся к возврату, не к статусу отправления и не к документу потери. Ответ содержит имя товара и адрес места, поэтому список возвратов в очередь заказов не пишется.

Потеря и утилизация грузоместа есть в других методах, не в статусе FBS: `LOST` у грузоместа поставки, `OZON_LOSS` у причины списания аналитики, статус коробки «потеряна» и «утилизирована» в `POST /v1/removal/from-stock/list` и `POST /v1/removal/from-supply/list`. Это FBO-вывоз, не отправление FBS. `POST /v1/returns/settings/utilization/info` и `/history` читают настройки, `/update` ничего не меняет, потому что мы его не вызываем.

Причины отмены: `POST /v2/posting/fbs/cancel-reason/list` без тела, в строке есть `id`, `title`, `type_id`. `POST /v1/posting/fbs/cancel-reason` требует связанные номера. `POST /v1/cancel-reason/list` тоже отдаёт причины. `POST /v2/posting/fbs/cancel` отменяет отправление и не вызывается. В очереди остаётся только числовой `cancel_reason_id`, без текста.

## Копия базы

В конце цикла `serve` пишет соседний файл `ozon.sqlite3.bak` через API backup SQLite и заменяет его целиком. Незафиксированная транзакция в копию не попадает. Команда `python -m ozon_connect backup` делает то же без опроса. Восстановление — заменить рабочий файл этой копией, не копировать живой файл поверх WAL вручную.

## Расходы Ozon

При открытой записи `serve` раз в час пишет расходы Ozon по отправлениям, у которых уже есть отгрузка (принятым Ozon не раньше 45 дней назад): доп. поля заказа «Комиссия Ozon», «Логистика Ozon», «Эквайринг Ozon», «Прочие расходы Ozon» (тип «число») и их сумму в накладные расходы отгрузки (`overhead`, распределение по цене).

- Пока Ozon не начислил, пишется расчётная комиссия из `financial_data` (`POST /v3/posting/fbs/get`). Ноль не пишется.
- После начисления суммы заменяются фактическими: `POST /v1/finance/accrual/postings` (комиссия тип 69, логистика по имени типа из `/v1/finance/accrual/types`, остальное в «Прочие») и эквайринг (тип 1) из `POST /v1/finance/accrual/by-day`, которого нет в `/postings`. `/v3/finance/transaction/list` Ozon отключил 08.09.2026.
- Расход положительный, возврат денег от Ozon его уменьшает. Накладные не бывают меньше нуля.
- Поля создаёт `fbs-cost-fields` (права администратора МойСклад, только при открытой записи). Без полей расходы не пишутся, в журнале строка «нет доп. полей». Ручной проход: `fbs-costs --account CCR`.

## Комментарий заказа

Новый заказ получает комментарий по шаблону TopSeller: строка «ОЗОН ФБС <кабинет> — отправление <номер>», затем по каждому товару артикул, цена, имя и количество, потом сумма, дата отгрузки (МСК), верхний и нижний штрихкод наклейки, тип оплаты, регион, город и «юрлицо — покупатель». Данные берутся из `POST /v3/posting/fbs/get` с `analytics_data` и `barcodes`. Пустые строки не пишутся: у FBS CCR Ozon отдаёт пустые регион и город (проверено 20.12.2026). Если Ozon не ответил, заказ создаётся без комментария. Уже созданные заказы и правки сотрудников скрипт не трогает.
