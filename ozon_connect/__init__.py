"""Ozon Connect: отдельный процесс рядом с moysklad-hub.

serve отвечает только на /healthz и /readyz и базу не открывает.
import и fbs-poll читают внешние API и пишут только свою SQLite.
В МойСклад и в подписки Ozon этот пакет не пишет.
"""

__version__ = "0.1.0"
