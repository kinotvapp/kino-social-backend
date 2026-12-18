"""PostgreSQL storage for the coins service: its own tables (`coin_*`), its own DSN (KINO_COINS_DSN), its own pool.

Same conventions as Kino Social's db.py (`?` placeholders, epoch milliseconds) but a separate copy on purpose, so the service
can be lifted out of Social's repo without dragging Social's schema along."""
import time
from contextlib import contextmanager

from psycopg_pool import ConnectionPool

SCHEMA = """
CREATE TABLE IF NOT EXISTS coin_ledger (
    id BIGSERIAL PRIMARY KEY,
    account TEXT NOT NULL,
    amount INTEGER NOT NULL,
    kind TEXT NOT NULL,
    counterpart TEXT,
    context_id TEXT,
    created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS coin_ledger_account ON coin_ledger (account);
CREATE INDEX IF NOT EXISTS coin_ledger_context ON coin_ledger (context_id) WHERE kind = 'gift_in';
CREATE INDEX IF NOT EXISTS coin_ledger_buy ON coin_ledger (account, context_id) WHERE kind = 'buy_out';
-- An account erase looks rows up by counterpart, and in coin_blocks and coin_sessions by account: without these it scanned the
-- whole table (1.6M ledger rows: longer than the app waits). Built once at the first start that has them.
CREATE INDEX IF NOT EXISTS coin_ledger_counterpart ON coin_ledger (counterpart) WHERE counterpart IS NOT NULL;
CREATE TABLE IF NOT EXISTS coin_notices (account TEXT NOT NULL, notice_id TEXT NOT NULL, seen_at BIGINT NOT NULL, PRIMARY KEY (account, notice_id));
-- Who already got the welcome gift. It outlives an account erase (only the HMAC account id, kept so an erase plus a new sign-in
-- cannot collect the gift again); filled once from the gifts given before this table existed. Once it has rows the fill is
-- skipped (a one-time check, no scan): on the live ledger the scan takes ~18 s, too long for every start.
CREATE TABLE IF NOT EXISTS coin_welcome_given (account TEXT PRIMARY KEY, created_at BIGINT NOT NULL);
-- When an account was erased, in epoch SECONDS (the unit of a gate token's iat): a token signed before it no longer opens a
-- session, so the person's other devices cannot bring the account back by themselves. Only the HMAC account id.
CREATE TABLE IF NOT EXISTS coin_erased (account TEXT PRIMARY KEY, erased_at_s BIGINT NOT NULL);
INSERT INTO coin_welcome_given (account, created_at)
    SELECT account, MIN(created_at) FROM coin_ledger WHERE kind = 'gift' AND context_id = 'welcome-100'
        AND NOT EXISTS (SELECT 1 FROM coin_welcome_given) GROUP BY account
    ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS coin_blocks (block_id TEXT PRIMARY KEY, account TEXT NOT NULL, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS coin_blocks_account ON coin_blocks (account);
CREATE TABLE IF NOT EXISTS coin_daily (
    account TEXT NOT NULL,
    day BIGINT NOT NULL,
    carry_seconds INTEGER NOT NULL DEFAULT 0,
    coins INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account, day)
);
CREATE TABLE IF NOT EXISTS coin_challenges (challenge TEXT PRIMARY KEY, expires_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS coin_devices (
    account TEXT NOT NULL,
    device_hash TEXT NOT NULL,
    device_key TEXT NOT NULL,
    bound_iat BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (account, device_hash)
);
CREATE TABLE IF NOT EXISTS coin_sessions (
    key TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    device_hash TEXT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS coin_sessions_account ON coin_sessions (account);
"""

TABLES = ["coin_ledger", "coin_blocks", "coin_daily", "coin_challenges", "coin_devices", "coin_sessions", "coin_notices",
          "coin_welcome_given", "coin_erased"]


def now_ms() -> int:
    return int(time.time() * 1000)


class Row(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


class Result:
    def __init__(self, rows: list, rowcount: int):
        self._rows = rows
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


def _sql(text: str) -> str:
    return text.replace("%", "%%").replace("?", "%s")


def _run(conn, sql, params) -> Result:
    cur = conn.execute(_sql(sql), tuple(params))
    rows = cur.fetchall() if cur.description else []
    return Result(rows, cur.rowcount)


class _Bound:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params=()) -> Result:
        return _run(self._conn, sql, params)


class Database:
    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 8):
        self.pool = ConnectionPool(dsn, min_size=min_size, max_size=max_size, open=True,
                                   kwargs={"autocommit": True, "row_factory": _row_factory})
        with self.pool.connection() as conn:
            conn.execute(SCHEMA)

    def execute(self, sql: str, params=()) -> Result:
        with self.pool.connection() as conn:
            return _run(conn, sql, params)

    @contextmanager
    def transaction(self):
        with self.pool.connection() as conn, conn.transaction():
            yield _Bound(conn)

    def truncate_all(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY")

    def close(self) -> None:
        self.pool.close()


def connect(dsn: str) -> Database:
    return Database(dsn)
