"""Ozon Connect: отдельный процесс рядом с moysklad-hub.

serve отвечает на /healthz и /readyz. Обработчик HTTP базу не открывает.
При OZON_FBS_ENABLED=1 отдельный поток опрашивает FBS каждые 5 минут и пишет только свою SQLite.
import и fbs-poll читают внешние API и пишут только свою SQLite.
В МойСклад и в подписки Ozon этот пакет не пишет.
"""

__version__ = "0.1.0"
