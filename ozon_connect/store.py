"""SQLite Ozon Connect. serve файл не открывает. import, report и fbs-poll открывают."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from ozon_connect.errors import OzonError
from ozon_connect.fbs_policy import placement
from ozon_connect.mapping import Audit, Link, candidates_blob, candidates_from_blob, skus_blob, skus_from_blob

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL COLLATE BINARY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS mappings (
    account_id TEXT NOT NULL COLLATE BINARY,
    offer_id TEXT NOT NULL COLLATE BINARY,
    ozon_product_id TEXT,
    ozon_skus TEXT,
    ms_id TEXT,
    ms_type TEXT,
    ms_article TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    candidates TEXT,
    created_at TEXT NOT NULL,
    last_verified_at TEXT NOT NULL,
    PRIMARY KEY (account_id, offer_id),
    CHECK (account_id <> ''),
    CHECK (offer_id <> ''),
    CHECK (status IN (
        'matched', 'ambiguous', 'missing', 'archived', 'service', 'empty_article', 'conflict'
    ))
);
CREATE TABLE IF NOT EXISTS catalog_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL COLLATE BINARY,
    run_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity_type TEXT
);
CREATE TABLE IF NOT EXISTS fbs_inbox (
    event_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    source TEXT NOT NULL,
    state TEXT NOT NULL,
    received_at TEXT NOT NULL,
    CHECK (source IN ('push', 'poll', 'loss')),
    CHECK (state = 'held')
);
CREATE TABLE IF NOT EXISTS fbs_status_history (
    event_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    source TEXT NOT NULL,
    message_type TEXT NOT NULL,
    status TEXT NOT NULL,
    substatus TEXT NOT NULL,
    ozon_state TEXT NOT NULL,
    previous_state TEXT NOT NULL,
    warehouse_id TEXT NOT NULL,
    shipment_date TEXT NOT NULL,
    in_process_at TEXT NOT NULL,
    delivering_date TEXT NOT NULL,
    delivery_end TEXT NOT NULL,
    cancel_reason_id TEXT NOT NULL,
    cancellation_type TEXT NOT NULL,
    cancelled_after_ship TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    order_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    apply_state TEXT NOT NULL,
    organization TEXT NOT NULL,
    project TEXT NOT NULL,
    ms_store TEXT NOT NULL,
    route_ready INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    ms_state_required TEXT NOT NULL,
    loss_comment TEXT NOT NULL,
    CHECK (source IN ('push', 'poll', 'loss')),
    CHECK (apply_state IN ('current', 'stale', 'conflict', 'note')),
    CHECK (route_ready IN (0, 1)),
    CHECK (outcome IN ('open', 'delivered', 'cancelled', 'returned_to_warehouse', 'loss'))
);
CREATE INDEX IF NOT EXISTS fbs_history_posting
    ON fbs_status_history (account_id, posting_number, received_at);
CREATE TABLE IF NOT EXISTS fbs_postings (
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    status TEXT NOT NULL,
    substatus TEXT NOT NULL,
    ozon_state TEXT NOT NULL,
    warehouse_id TEXT NOT NULL,
    organization TEXT NOT NULL,
    project TEXT NOT NULL,
    ms_store TEXT NOT NULL,
    route_ready INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    ms_state_required TEXT NOT NULL,
    loss_comment TEXT NOT NULL,
    order_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    event_key TEXT NOT NULL,
    PRIMARY KEY (account_id, posting_number),
    CHECK (route_ready IN (0, 1)),
    CHECK (outcome IN ('open', 'delivered', 'cancelled', 'returned_to_warehouse', 'loss'))
);
CREATE TABLE IF NOT EXISTS fbs_poll_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL COLLATE BINARY,
    since_at TEXT NOT NULL,
    until_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    postings INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    CHECK (status IN ('incomplete', 'complete'))
);
CREATE TABLE IF NOT EXISTS fbs_poll_watermark (
    account_id TEXT PRIMARY KEY COLLATE BINARY,
    covered_until TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fbs_apply (
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    phase TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    ms_order_id TEXT NOT NULL DEFAULT '',
    ms_demand_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, posting_number)
);
CREATE TABLE IF NOT EXISTS fbs_costs (
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    source TEXT NOT NULL,
    commission TEXT NOT NULL,
    logistics TEXT NOT NULL,
    acquiring TEXT NOT NULL,
    other TEXT NOT NULL,
    written_at TEXT NOT NULL,
    PRIMARY KEY (account_id, posting_number),
    CHECK (source IN ('estimate', 'actual'))
);
CREATE TABLE IF NOT EXISTS fbs_acquiring (
    account_id TEXT NOT NULL COLLATE BINARY,
    accrual_id TEXT NOT NULL,
    unit_number TEXT NOT NULL COLLATE BINARY,
    amount TEXT NOT NULL,
    PRIMARY KEY (account_id, accrual_id)
);
CREATE TABLE IF NOT EXISTS fbs_accrual_days (
    account_id TEXT NOT NULL COLLATE BINARY,
    day TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (account_id, day)
);
CREATE TABLE IF NOT EXISTS fbs_seen (
    event_key TEXT PRIMARY KEY COLLATE BINARY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fbs_lease (
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    owner TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (account_id, posting_number)
);
CREATE TABLE IF NOT EXISTS fbs_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ms_directory (
    account_id TEXT NOT NULL COLLATE BINARY,
    role TEXT NOT NULL,
    name TEXT NOT NULL COLLATE BINARY,
    uuid TEXT NOT NULL,
    status TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (account_id, role, name),
    CHECK (role IN (
        'organization', 'project', 'store', 'customerorder_state',
        'counterparty', 'contract', 'saleschannel'
    )),
    CHECK (status IN ('matched', 'missing', 'ambiguous'))
);
CREATE TABLE IF NOT EXISTS fbo_postings (
    account_id TEXT NOT NULL COLLATE BINARY,
    posting_number TEXT NOT NULL COLLATE BINARY,
    status TEXT NOT NULL,
    substatus TEXT NOT NULL DEFAULT '',
    in_process_at TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    ms_order_id TEXT NOT NULL DEFAULT '',
    ms_demand_id TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, posting_number)
);
CREATE TABLE IF NOT EXISTS fbo_window (
    account_id TEXT PRIMARY KEY COLLATE BINARY,
    since_read TEXT NOT NULL
);
"""


_OZON_UID = 10001
_OZON_GID = 10001


def _widen_directory(conn: sqlite3.Connection) -> None:
    """Старые базы не пускали контрагента, договор и канал продаж в ms_directory."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'ms_directory'"
    ).fetchone()
    if row is None or "counterparty" in (row[0] or ""):
        return
    conn.executescript(
        """
        DROP TABLE IF EXISTS ms_directory_new;
        CREATE TABLE ms_directory_new (
            account_id TEXT NOT NULL COLLATE BINARY,
            role TEXT NOT NULL,
            name TEXT NOT NULL COLLATE BINARY,
            uuid TEXT NOT NULL,
            status TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            PRIMARY KEY (account_id, role, name),
            CHECK (role IN (
                'organization', 'project', 'store', 'customerorder_state',
                'counterparty', 'contract', 'saleschannel'
            )),
            CHECK (status IN ('matched', 'missing', 'ambiguous'))
        );
        INSERT INTO ms_directory_new (account_id, role, name, uuid, status, checked_at)
            SELECT account_id, role, name, uuid, status, checked_at FROM ms_directory;
        DROP TABLE ms_directory;
        ALTER TABLE ms_directory_new RENAME TO ms_directory;
        """
    )


def _widen_fbo(conn: sqlite3.Connection) -> None:
    """Старые базы FBO не хранили подстатус: delivered мог прийти только им."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fbo_postings)")}
    if cols and "substatus" not in cols:
        conn.execute("ALTER TABLE fbo_postings ADD COLUMN substatus TEXT NOT NULL DEFAULT ''")


def own_db_files(path: Path) -> None:
    """Если команда запущена от root (docker exec мимо entrypoint), отдать файлы uid 10001.

    serve падает до ozon через entrypoint; root-owned sqlite/-wal/-shm ломают опрос.
    """
    if os.geteuid() != 0:
        return
    # uid 10001 может подложить symlink: от root нельзя chown за пределы тома.
    for candidate in (path.parent, path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal")):
        if candidate.is_symlink() or not candidate.exists():
            continue
        os.chown(candidate, _OZON_UID, _OZON_GID, follow_symlinks=False)


class Store:
    def __init__(self, path: Path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path)
        except (OSError, sqlite3.Error) as error:
            raise OzonError(
                f"не открыть SQLite {path}: {error}. "
                "Проверьте права на /data (volume часто root, нужен entrypoint chown)",
                "DATABASE",
            ) from error
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(_SCHEMA)
        _widen_directory(self.conn)
        _widen_fbo(self.conn)
        self.conn.executemany(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            ((1, "schema"), (2, "fbs-inbox"), (3, "fbs-queue"), (4, "ms-directory"), (5, "fbo-postings")),
        )
        self.conn.commit()
        own_db_files(path)

    def close(self) -> None:
        self.conn.close()

    def begin_run(self, account_id: str, now: str) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO import_runs (account_id, started_at, status, reason)
            VALUES (?, ?, 'incomplete', 'incomplete_fetch')
            """,
            (account_id, now),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def fail_run(self, run_id: int, now: str, error: str) -> None:
        self.conn.execute(
            """
            UPDATE import_runs
            SET finished_at = ?, status = 'incomplete', reason = 'incomplete_fetch', error = ?
            WHERE id = ?
            """,
            (now, error, run_id),
        )
        self.conn.commit()

    def latest_run(self, account_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT * FROM import_runs
            WHERE account_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()

    def latest_complete_run(self, account_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT * FROM import_runs
            WHERE account_id = ? AND status = 'complete'
            ORDER BY id DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()

    def load_mappings(self, account_id: str) -> dict[str, Link]:
        rows = self.conn.execute(
            "SELECT * FROM mappings WHERE account_id = ? ORDER BY offer_id",
            (account_id,),
        ).fetchall()
        return {row["offer_id"]: _link(row) for row in rows}

    def load_audit(self, account_id: str) -> list[Audit]:
        rows = self.conn.execute(
            """
            SELECT source, source_id, kind, entity_type
            FROM catalog_audit
            WHERE account_id = ?
            ORDER BY source, kind, source_id
            """,
            (account_id,),
        ).fetchall()
        return [Audit(row["source"], row["source_id"], row["kind"], row["entity_type"]) for row in rows]

    def publish(self, account_id: str, run_id: int, links: list[Link], audits: list[Audit], now: str) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM mappings WHERE account_id = ?", (account_id,))
            self.conn.executemany(
                """
                INSERT INTO mappings (
                    account_id, offer_id, ozon_product_id, ozon_skus, ms_id, ms_type, ms_article,
                    status, reason, candidates, created_at, last_verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        account_id,
                        link.offer_id,
                        link.ozon_product_id,
                        skus_blob(link.ozon_skus),
                        link.ms_id,
                        link.ms_type,
                        link.ms_article,
                        link.status,
                        link.reason,
                        candidates_blob(link.candidates),
                        link.created_at,
                        link.last_verified_at,
                    )
                    for link in links
                ],
            )
            self.conn.execute("DELETE FROM catalog_audit WHERE account_id = ?", (account_id,))
            self.conn.executemany(
                """
                INSERT INTO catalog_audit (account_id, run_id, source, source_id, kind, entity_type)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (account_id, run_id, item.source, item.source_id, item.kind, item.entity_type)
                    for item in audits
                ],
            )
            self.conn.execute(
                """
                UPDATE import_runs
                SET finished_at = ?, status = 'complete', reason = NULL, error = NULL
                WHERE id = ?
                """,
                (now, run_id),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def record_fbs(self, row: dict) -> str:
        """Один факт. Повтор ключа историю не удлиняет. В МойСклад строка не уходит."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO fbs_inbox (
                    event_key, account_id, posting_number, source, state, received_at
                ) VALUES (?, ?, ?, ?, 'held', ?)
                """,
                (
                    row["event_key"], row["account_id"], row["posting_number"],
                    row["source"], row["received_at"],
                ),
            )
            self._mark_seen(row["event_key"], row["received_at"])
            if cursor.rowcount == 0:
                self.conn.commit()
                return "duplicate"
            current = self.conn.execute(
                """
                SELECT status, substatus, outcome, order_at
                FROM fbs_postings
                WHERE account_id = ? AND posting_number = ?
                """,
                (row["account_id"], row["posting_number"]),
            ).fetchone()
            decision = placement(None if current is None else dict(current), row)
            stored = dict(row)
            stored["apply_state"] = decision
            self.conn.execute(
                """
                INSERT INTO fbs_status_history (
                    event_key, account_id, posting_number, source, message_type,
                    status, substatus, ozon_state, previous_state, warehouse_id,
                    shipment_date, in_process_at, delivering_date, delivery_end,
                    cancel_reason_id, cancellation_type, cancelled_after_ship,
                    observed_at, order_at, received_at, lines_json, apply_state,
                    organization, project, ms_store, route_ready, outcome,
                    ms_state_required, loss_comment
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    stored["event_key"], stored["account_id"], stored["posting_number"],
                    stored["source"], stored["message_type"], stored["status"], stored["substatus"],
                    stored["ozon_state"], stored["previous_state"], stored["warehouse_id"],
                    stored["shipment_date"], stored["in_process_at"], stored["delivering_date"],
                    stored["delivery_end"], stored["cancel_reason_id"], stored["cancellation_type"],
                    stored["cancelled_after_ship"], stored["observed_at"], stored["order_at"],
                    stored["received_at"], stored["lines_json"], stored["apply_state"],
                    stored["organization"], stored["project"], stored["ms_store"],
                    stored["route_ready"], stored["outcome"], stored["ms_state_required"],
                    stored["loss_comment"],
                ),
            )
            if decision == "current":
                self._upsert_posting(stored)
            self.conn.commit()
            return "inserted" if decision == "current" else decision
        except Exception:
            self.conn.rollback()
            raise

    def _mark_seen(self, event_key: str, received_at: str) -> None:
        self.conn.execute(
            """
            INSERT INTO fbs_seen (event_key, seen_at) VALUES (?, ?)
            ON CONFLICT(event_key) DO UPDATE SET seen_at = MAX(seen_at, excluded.seen_at)
            """,
            (event_key, received_at),
        )

    def seen_at(self, event_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT seen_at FROM fbs_seen WHERE event_key = ?", (event_key,)
        ).fetchone()
        return row["seen_at"] if row else None

    def take_lease(self, account_id: str, posting_number: str, owner: str, now: str, until: str) -> bool:
        """Одно отправление — один исполнитель. Просроченная аренда переходит новому."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT owner, expires_at FROM fbs_lease WHERE account_id = ? AND posting_number = ?",
                (account_id, posting_number),
            ).fetchone()
            if row is not None and row["owner"] != owner and row["expires_at"] > now:
                self.conn.rollback()
                return False
            self.conn.execute(
                """
                INSERT INTO fbs_lease (account_id, posting_number, owner, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, posting_number) DO UPDATE SET
                    owner = excluded.owner,
                    expires_at = excluded.expires_at
                """,
                (account_id, posting_number, owner, until),
            )
            self.conn.commit()
            return True
        except Exception:
            self.conn.rollback()
            raise

    def renew_lease(self, account_id: str, posting_number: str, owner: str, until: str) -> bool:
        """Продлить только свою аренду. Строки нет — её уже забирали и сняли, документ мог появиться."""
        cursor = self.conn.execute(
            "UPDATE fbs_lease SET expires_at = ? WHERE account_id = ? AND posting_number = ? AND owner = ?",
            (until, account_id, posting_number, owner),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def drop_lease(self, account_id: str, posting_number: str, owner: str) -> None:
        self.conn.execute(
            "DELETE FROM fbs_lease WHERE account_id = ? AND posting_number = ? AND owner = ?",
            (account_id, posting_number, owner),
        )
        self.conn.commit()

    def _upsert_posting(self, row: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO fbs_postings (
                account_id, posting_number, status, substatus, ozon_state, warehouse_id,
                organization, project, ms_store, route_ready, outcome, ms_state_required,
                loss_comment, order_at, received_at, event_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id, posting_number) DO UPDATE SET
                status = excluded.status,
                substatus = excluded.substatus,
                ozon_state = excluded.ozon_state,
                warehouse_id = excluded.warehouse_id,
                organization = excluded.organization,
                project = excluded.project,
                ms_store = excluded.ms_store,
                route_ready = excluded.route_ready,
                outcome = excluded.outcome,
                ms_state_required = excluded.ms_state_required,
                loss_comment = excluded.loss_comment,
                order_at = excluded.order_at,
                received_at = excluded.received_at,
                event_key = excluded.event_key
            """,
            (
                row["account_id"], row["posting_number"], row["status"], row["substatus"],
                row["ozon_state"], row["warehouse_id"], row["organization"], row["project"],
                row["ms_store"], row["route_ready"], row["outcome"], row["ms_state_required"],
                row["loss_comment"], row["order_at"], row["received_at"], row["event_key"],
            ),
        )

    def posting(self, account_id: str, posting_number: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM fbs_postings WHERE account_id = ? AND posting_number = ?",
            (account_id, posting_number),
        ).fetchone()

    def postings(self, account_id: str | None = None) -> list[sqlite3.Row]:
        if account_id is None:
            return self.conn.execute(
                "SELECT * FROM fbs_postings ORDER BY account_id, posting_number"
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM fbs_postings WHERE account_id = ? ORDER BY posting_number",
            (account_id,),
        ).fetchall()

    def begin_poll(self, account_id: str, since_at: str, until_at: str, started_at: str) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO fbs_poll_runs (account_id, since_at, until_at, started_at, status, postings)
            VALUES (?, ?, ?, ?, 'incomplete', 0)
            """,
            (account_id, since_at, until_at, started_at),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def complete_poll(self, run_id: int, postings: int, covered_until: str, finished_at: str) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            run = self.conn.execute("SELECT account_id FROM fbs_poll_runs WHERE id = ?", (run_id,)).fetchone()
            self.conn.execute(
                """
                UPDATE fbs_poll_runs
                SET finished_at = ?, status = 'complete', postings = ?, error = NULL
                WHERE id = ?
                """,
                (finished_at, postings, run_id),
            )
            self.conn.execute(
                """
                INSERT INTO fbs_poll_watermark (account_id, covered_until, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    covered_until = excluded.covered_until,
                    updated_at = excluded.updated_at
                WHERE excluded.covered_until > fbs_poll_watermark.covered_until
                """,
                (run["account_id"], covered_until, finished_at),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def fail_poll(self, run_id: int, finished_at: str, error: str) -> None:
        self.conn.execute(
            """
            UPDATE fbs_poll_runs
            SET finished_at = ?, status = 'incomplete', error = ?
            WHERE id = ?
            """,
            (finished_at, error[:200], run_id),
        )
        self.conn.commit()

    def watermark(self, account_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT covered_until FROM fbs_poll_watermark WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        return None if row is None else row["covered_until"]

    def poll_runs(self, account_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM fbs_poll_runs WHERE account_id = ? ORDER BY id",
            (account_id,),
        ).fetchall()

    def fbs_history(self, account_id: str | None = None) -> list[sqlite3.Row]:
        if account_id is None:
            query = "SELECT * FROM fbs_status_history ORDER BY account_id, posting_number, received_at, event_key"
            return self.conn.execute(query).fetchall()
        return self.conn.execute(
            """
            SELECT * FROM fbs_status_history
            WHERE account_id = ?
            ORDER BY posting_number, received_at, event_key
            """,
            (account_id,),
        ).fetchall()

    def fbs_counts(self) -> dict[str, int]:
        inbox = self.conn.execute("SELECT COUNT(*) FROM fbs_inbox").fetchone()[0]
        history = self.conn.execute("SELECT COUNT(*) FROM fbs_status_history").fetchone()[0]
        return {"inbox": int(inbox), "history": int(history)}

    def save_directory(self, rows: list[dict]) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO ms_directory (account_id, role, name, uuid, status, checked_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, role, name) DO UPDATE SET
                    uuid = excluded.uuid,
                    status = excluded.status,
                    checked_at = excluded.checked_at
                """,
                [
                    (row["account_id"], row["role"], row["name"], row["uuid"], row["status"], row["checked_at"])
                    for row in rows
                ],
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def costs_row(self, account_id: str, posting_number: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM fbs_costs WHERE account_id = ? AND posting_number = ?",
            (account_id, posting_number),
        ).fetchone()

    def save_costs(self, account_id: str, posting_number: str, source: str, values: dict, written_at: str) -> None:
        self.conn.execute(
            """
            INSERT INTO fbs_costs (account_id, posting_number, source, commission, logistics, acquiring, other, written_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (account_id, posting_number) DO UPDATE SET
                source = excluded.source, commission = excluded.commission, logistics = excluded.logistics,
                acquiring = excluded.acquiring, other = excluded.other, written_at = excluded.written_at
            """,
            (account_id, posting_number, source, str(values["commission"]), str(values["logistics"]),
             str(values["acquiring"]), str(values["other"]), written_at),
        )
        self.conn.commit()

    def day_fetched(self, account_id: str, day: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM fbs_accrual_days WHERE account_id = ? AND day = ?", (account_id, day),
        ).fetchone() is not None

    def save_acquiring(self, account_id: str, rows: list[tuple[str, str, str]], day: str, settled: bool, now: str) -> None:
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO fbs_acquiring (account_id, accrual_id, unit_number, amount) VALUES (?, ?, ?, ?)
                ON CONFLICT (account_id, accrual_id) DO UPDATE SET unit_number = excluded.unit_number, amount = excluded.amount
                """,
                [(account_id, accrual_id, unit, amount) for accrual_id, unit, amount in rows],
            )
            if settled:
                self.conn.execute(
                    "INSERT OR REPLACE INTO fbs_accrual_days (account_id, day, fetched_at) VALUES (?, ?, ?)",
                    (account_id, day, now),
                )

    def acquiring_for(self, account_id: str, units: tuple[str, ...]) -> list[str]:
        marks = ",".join("?" for _ in units)
        return [row["amount"] for row in self.conn.execute(
            f"SELECT amount FROM fbs_acquiring WHERE account_id = ? AND unit_number IN ({marks})",
            (account_id, *units),
        )]

    def apply_row(self, account_id: str, posting_number: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM fbs_apply WHERE account_id = ? AND posting_number = ?",
            (account_id, posting_number),
        ).fetchone()

    def save_apply(
        self,
        account_id: str,
        posting_number: str,
        phase: str,
        detail: str,
        now: str,
        *,
        ms_order_id: str = "",
        ms_demand_id: str = "",
    ) -> None:
        current = self.apply_row(account_id, posting_number)
        order_id = ms_order_id or (current["ms_order_id"] if current else "")
        demand_id = ms_demand_id or (current["ms_demand_id"] if current else "")
        self.conn.execute(
            """
            INSERT INTO fbs_apply (
                account_id, posting_number, phase, detail, ms_order_id, ms_demand_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, posting_number) DO UPDATE SET
                phase = excluded.phase,
                detail = excluded.detail,
                ms_order_id = excluded.ms_order_id,
                ms_demand_id = excluded.ms_demand_id,
                updated_at = excluded.updated_at
            """,
            (account_id, posting_number, phase, detail, order_id, demand_id, now),
        )
        self.conn.commit()

    def add_alert(self, account_id: str, posting_number: str, code: str, message: str, now: str) -> int | None:
        """None, если этот код по отправлению уже доставлен. Неотправленный — тот же id для повтора."""
        seen = self.conn.execute(
            """
            SELECT id, sent FROM fbs_alerts
            WHERE account_id = ? AND posting_number = ? AND code = ?
            ORDER BY id LIMIT 1
            """,
            (account_id, posting_number, code),
        ).fetchone()
        if seen is not None:
            return None if seen["sent"] else seen["id"]
        cursor = self.conn.execute(
            """
            INSERT INTO fbs_alerts (account_id, posting_number, code, message, created_at, sent)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (account_id, posting_number, code, message, now),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def mark_alert_sent(self, alert_id: int) -> None:
        self.conn.execute("UPDATE fbs_alerts SET sent = 1 WHERE id = ?", (alert_id,))
        self.conn.commit()

    def directory(self, account_id: str | None = None) -> list[sqlite3.Row]:
        if account_id is None:
            return self.conn.execute(
                "SELECT * FROM ms_directory ORDER BY account_id, role, name"
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM ms_directory WHERE account_id = ? ORDER BY role, name",
            (account_id,),
        ).fetchall()

    def save_fbo(self, account_id: str, row: dict, observed_at: str) -> None:
        self.conn.execute(
            """
            INSERT INTO fbo_postings (
                account_id, posting_number, status, substatus, in_process_at, lines_json, observed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (account_id, posting_number) DO UPDATE SET
                status = excluded.status,
                substatus = excluded.substatus,
                in_process_at = excluded.in_process_at,
                lines_json = excluded.lines_json,
                observed_at = excluded.observed_at
            """,
            (
                account_id, row["posting_number"], row["status"], row.get("substatus") or "",
                row["in_process_at"], row["lines_json"], observed_at,
            ),
        )
        self.conn.commit()

    def fbo_since_read(self, account_id: str) -> str:
        row = self.conn.execute("SELECT since_read FROM fbo_window WHERE account_id = ?", (account_id,)).fetchone()
        return row["since_read"] if row else ""

    def set_fbo_since_read(self, account_id: str, since: str) -> None:
        self.conn.execute(
            "INSERT INTO fbo_window (account_id, since_read) VALUES (?, ?) "
            "ON CONFLICT (account_id) DO UPDATE SET since_read = excluded.since_read",
            (account_id, since),
        )
        self.conn.commit()

    def fbo_postings(self, account_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM fbo_postings WHERE account_id = ? ORDER BY in_process_at, posting_number",
            (account_id,),
        ).fetchall()

    def save_fbo_result(self, account_id: str, posting_number: str, result: dict, now: str) -> None:
        self.conn.execute(
            """
            UPDATE fbo_postings SET phase = ?, detail = ?,
                ms_order_id = CASE WHEN ? <> '' THEN ? ELSE ms_order_id END,
                ms_demand_id = CASE WHEN ? <> '' THEN ? ELSE ms_demand_id END,
                applied_at = ?
            WHERE account_id = ? AND posting_number = ?
            """,
            (
                result["phase"], result["detail"],
                result.get("ms_order_id", ""), result.get("ms_order_id", ""),
                result.get("ms_demand_id", ""), result.get("ms_demand_id", ""),
                now, account_id, posting_number,
            ),
        )
        self.conn.commit()


def backup_file(source: Path, dest: Path) -> None:
    """Согласованная копия через SQLite backup. Каталог базы не меняется."""
    if not source.exists():
        raise OzonError("базы ещё нет, копировать нечего", "NO_DATABASE")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(dest.name + ".tmp")
    if temporary.exists():
        temporary.unlink()
    src = sqlite3.connect(source, timeout=5)
    dst = sqlite3.connect(temporary, timeout=5)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.replace(temporary, dest)
    own_db_files(dest)


def restore_file(backup: Path, target: Path) -> None:
    if not backup.exists():
        raise OzonError("копии базы нет", "NO_DATABASE")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".restore")
    if temporary.exists():
        temporary.unlink()
    src = sqlite3.connect(backup, timeout=5)
    dst = sqlite3.connect(temporary, timeout=5)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.replace(temporary, target)


def _link(row: sqlite3.Row) -> Link:
    return Link(
        offer_id=row["offer_id"],
        ozon_product_id=row["ozon_product_id"],
        ozon_skus=skus_from_blob(row["ozon_skus"]),
        ms_id=row["ms_id"],
        ms_type=row["ms_type"],
        ms_article=row["ms_article"],
        status=row["status"],
        reason=row["reason"],
        candidates=candidates_from_blob(row["candidates"]),
        created_at=row["created_at"],
        last_verified_at=row["last_verified_at"],
    )
