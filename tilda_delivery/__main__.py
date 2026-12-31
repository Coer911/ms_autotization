"""python -m tilda_delivery serve | probe

serve — HTTP для корзины.
probe — один живой запрос к Ozon по каждому методу (карта Санкт-Петербурга, первая точка,
        checkout с offer_id из аргумента). Печатает только структуру ответа, без токена.
        Нужен, чтобы сверить свёрнутые в документации поля с живым кабинетом.
"""

from __future__ import annotations

import json
import logging
import sys

from tilda_delivery.ozon import Item, OzonDelivery, OzonError, summarize
from tilda_delivery.server import App, make_server
from tilda_delivery.settings import SettingsError, load


def _shape(value, depth=0):
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        return {k: _shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0], depth + 1), f"×{len(value)}"] if value else []
    return type(value).__name__


def probe(settings, offer_id: str) -> int:
    if not settings.ozon_ready:
        print("OZON_DELIVERY_TOKEN не задан", file=sys.stderr)
        return 2
    oz = OzonDelivery(settings.ozon_token, settings.ozon_base_url)
    spb = {"left_bottom": {"lat": 59.90, "long": 30.25}, "right_top": {"lat": 59.97, "long": 30.40}}
    try:
        clusters = oz.clusters(spb, 13)
        print("map:", len(clusters), "кластеров")
        ids = [i for c in clusters for i in c["ids"]][:3]
        points = oz.points(ids) if ids else []
        print("points:", json.dumps(points[:1], ensure_ascii=False))
        if points and offer_id:
            raw = oz.checkout([Item(offer_id, 1)], settings.delivery_schema, point_id=points[0]["id"])
            print("checkout shape:", json.dumps(_shape(raw), ensure_ascii=False))
            print("summary:", json.dumps(summarize(raw), ensure_ascii=False, default=str))
    except OzonError as exc:
        print("Ozon:", exc, file=sys.stderr)
        return 1
    finally:
        oz.close()
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load()
    except SettingsError as exc:
        print(f"Настройки: {exc}", file=sys.stderr)
        return 2
    cmd = argv[0] if argv else "serve"
    if cmd == "serve":
        app = App(settings)
        logging.getLogger("tilda_delivery").info("старт %s", json.dumps(app.ready(), ensure_ascii=False))
        httpd = make_server(app, settings.host, settings.port)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
        return 0
    if cmd == "probe":
        return probe(settings, argv[1] if len(argv) > 1 else "")
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
