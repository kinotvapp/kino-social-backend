"""The ledger: the only place a balance changes. A balance is the sum of its entries, never a stored number, so it cannot drift.

Earning: 1 coin per 10 minutes watched, at most DAILY_CAP coins per UTC day per account. Giving: one coin, from a balance that
has it, to another account, as one transaction. Buying (a theme, for its author): a price, from a balance that covers it,
to the author, once per item. The welcome gift: WELCOME_AMOUNT coins, once per account."""
import re
import time

SECONDS_PER_COIN = 600
DAILY_CAP = 20
DAY_MS = 86_400_000
ACCOUNT_RE = re.compile(r"^[0-9a-f]{64}$")
ITEM_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MAX_PRICE = 1000
WELCOME_ID = "welcome-100"
WELCOME_AMOUNT = 100


class CoinsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def balance(db, account: str) -> int:
    return int(db.execute("SELECT COALESCE(SUM(amount), 0) FROM coin_ledger WHERE account = ?", (account,)).fetchone()[0])


def earned_today(db, account: str, now_ms: int) -> int:
    row = db.execute("SELECT coins FROM coin_daily WHERE account = ? AND day = ?", (account, now_ms // DAY_MS)).fetchone()
    return int(row["coins"]) if row else 0


def post_total(db, context_id: str) -> int:
    """The coins given on a post (a context): the number its coin button shows."""
    return int(db.execute("SELECT COUNT(*) FROM coin_ledger WHERE context_id = ? AND kind = 'gift_in'", (context_id,)).fetchone()[0])


def _lock(tx, account: str) -> None:
    tx.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (account,))


lock_account = _lock  # for the API's sign-in transaction: the same per-account lock the ledger takes


def credit_watch(db, account: str, block_id: str, seconds: int, now_ms: int) -> tuple[int, int]:
    """Credits the whole 10-minute units a reported block completes. Returns (coins credited, coins earned today).
    A block id already used credits nothing; what is left of a unit carries within the day and is dropped at midnight UTC."""
    if seconds <= 0:
        raise CoinsError("bad_block")
    day = now_ms // DAY_MS
    with db.transaction() as tx:
        _lock(tx, account)
        fresh = tx.execute("INSERT INTO coin_blocks (block_id, account, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                           (block_id, account, now_ms)).rowcount
        row = tx.execute("SELECT carry_seconds, coins FROM coin_daily WHERE account = ? AND day = ?", (account, day)).fetchone()
        carry, coins = (int(row["carry_seconds"]), int(row["coins"])) if row else (0, 0)
        if not fresh:
            return 0, coins
        total = carry + seconds
        units = min(total // SECONDS_PER_COIN, DAILY_CAP - coins)
        new_coins = coins + units
        new_carry = 0 if new_coins >= DAILY_CAP else total - (total // SECONDS_PER_COIN) * SECONDS_PER_COIN
        tx.execute("INSERT INTO coin_daily (account, day, carry_seconds, coins) VALUES (?, ?, ?, ?)"
                   " ON CONFLICT (account, day) DO UPDATE SET carry_seconds = EXCLUDED.carry_seconds, coins = EXCLUDED.coins",
                   (account, day, new_carry, new_coins))
        if units > 0:
            tx.execute("INSERT INTO coin_ledger (account, amount, kind, created_at) VALUES (?, ?, 'watch', ?)", (account, units, now_ms))
    return units, new_coins


def give(db, giver: str, to: str, context_id: str, now_ms: int) -> int:
    """One coin from [giver] to [to] on [context_id]. Returns the giver's balance after."""
    if not isinstance(to, str) or not ACCOUNT_RE.match(to):
        raise CoinsError("unknown_account")
    if to == giver:
        raise CoinsError("self_gift")
    with db.transaction() as tx:
        for account in sorted((giver, to)):  # always in the same order, so two gifts crossing cannot deadlock
            _lock(tx, account)
        have = int(tx.execute("SELECT COALESCE(SUM(amount), 0) FROM coin_ledger WHERE account = ?", (giver,)).fetchone()[0])
        if have < 1:
            raise CoinsError("no_balance")
        tx.execute("INSERT INTO coin_ledger (account, amount, kind, counterpart, context_id, created_at)"
                   " VALUES (?, -1, 'gift_out', ?, ?, ?)", (giver, to, context_id, now_ms))
        tx.execute("INSERT INTO coin_ledger (account, amount, kind, counterpart, context_id, created_at)"
                   " VALUES (?, 1, 'gift_in', ?, ?, ?)", (to, giver, context_id, now_ms))
    return have - 1


def purchase(db, buyer: str, author: str, item_id: str, price: int, now_ms: int) -> tuple[int, bool]:
    """[price] coins from [buyer] to [author] for [item_id] (a theme: "theme:<plugin>:<theme>"). Returns (the buyer's balance
    after, whether the buyer already owned it). Once per (buyer, item): a repeat charges nothing and says it was owned."""
    if not isinstance(author, str) or not ACCOUNT_RE.match(author):
        raise CoinsError("unknown_account")
    if not isinstance(item_id, str) or not ITEM_RE.match(item_id):
        raise CoinsError("bad_item")
    if isinstance(price, bool) or not isinstance(price, int) or not 1 <= price <= MAX_PRICE:
        raise CoinsError("bad_price")
    if author == buyer:
        raise CoinsError("self_purchase")
    with db.transaction() as tx:
        for account in sorted((buyer, author)):
            _lock(tx, account)
        have = int(tx.execute("SELECT COALESCE(SUM(amount), 0) FROM coin_ledger WHERE account = ?", (buyer,)).fetchone()[0])
        if tx.execute("SELECT 1 FROM coin_ledger WHERE account = ? AND kind = 'buy_out' AND context_id = ?", (buyer, item_id)).fetchone():
            return have, True
        if have < price:
            raise CoinsError("no_balance")
        tx.execute("INSERT INTO coin_ledger (account, amount, kind, counterpart, context_id, created_at)"
                   " VALUES (?, ?, 'buy_out', ?, ?, ?)", (buyer, -price, author, item_id, now_ms))
        tx.execute("INSERT INTO coin_ledger (account, amount, kind, counterpart, context_id, created_at)"
                   " VALUES (?, ?, 'buy_in', ?, ?, ?)", (author, price, buyer, item_id, now_ms))
    return have - price, False


def purchased(db, account: str) -> list[str]:
    """The items [account] bought, oldest first: what every device of the person may activate."""
    rows = db.execute("SELECT context_id FROM coin_ledger WHERE account = ? AND kind = 'buy_out' ORDER BY id", (account,)).fetchall()
    return [r["context_id"] for r in rows]


def grant_welcome(db, account: str, now_ms: int) -> bool:
    """The welcome gift, once per account, ever: coin_welcome_given outlives an account erase, so erasing and signing in again
    gives nothing. The ledger row still counts too. True when this call gave it."""
    with db.transaction() as tx:
        _lock(tx, account)
        given = (tx.execute("SELECT 1 FROM coin_welcome_given WHERE account = ?", (account,)).fetchone()
                 or tx.execute("SELECT 1 FROM coin_ledger WHERE account = ? AND kind = 'gift' AND context_id = ?",
                               (account, WELCOME_ID)).fetchone())
        tx.execute("INSERT INTO coin_welcome_given (account, created_at) VALUES (?, ?) ON CONFLICT DO NOTHING", (account, now_ms))
        if given:
            return False
        tx.execute("INSERT INTO coin_ledger (account, amount, kind, context_id, created_at) VALUES (?, ?, 'gift', ?, ?)",
                   (account, WELCOME_AMOUNT, WELCOME_ID, now_ms))
    return True


def pending_gift(db, account: str) -> dict | None:
    """The oldest gift the person has not seen announced, as {"id", "amount"}; None when there is none."""
    row = db.execute(
        "SELECT l.context_id AS id, l.amount AS amount FROM coin_ledger l WHERE l.account = ? AND l.kind = 'gift'"
        " AND NOT EXISTS (SELECT 1 FROM coin_notices n WHERE n.account = l.account AND n.notice_id = l.context_id)"
        " ORDER BY l.id LIMIT 1", (account,)).fetchone()
    return {"id": row["id"], "amount": int(row["amount"])} if row else None


def mark_gift_seen(db, account: str, notice_id: str, now_ms: int) -> None:
    """Records that the person saw the announcement of [notice_id] (once: a repeat changes nothing)."""
    db.execute("INSERT INTO coin_notices (account, notice_id, seen_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING", (account, notice_id, now_ms))


# What an account owns, erased with it. The ledger is handled apart: its rows go, and other accounts' rows that name it lose the
# name. coin_welcome_given and coin_erased are NOT here on purpose: they outlive the erase (see grant_welcome, erase_locked).
ACCOUNT_TABLES = ("coin_blocks", "coin_daily", "coin_devices", "coin_sessions", "coin_notices")


def erase_account(db, account: str, now_ms: int | None = None) -> bool:
    """Erases [account]: its balance and every ledger row of its own (watch credits, gifts and purchases, given or received),
    its watch reports, devices, sessions and seen notices. Rows of OTHER accounts stay, so nobody else's balance moves: a gift
    or a purchase this person paid stays with the receiver or author, and one paid to them stays spent by the payer, all with the
    counterpart set to NULL. Records when (coin_erased), so gate tokens signed before it no longer open a session.
    Returns whether there was anything to erase; an account that is already gone is not an error."""
    with db.transaction() as tx:
        _lock(tx, account)
        return erase_locked(tx, account, now_ms)


def erased_at_s(db, account: str) -> int:
    """When [account] was last erased, in epoch seconds (a gate token's iat unit); 0 when never."""
    row = db.execute("SELECT erased_at_s FROM coin_erased WHERE account = ?", (account,)).fetchone()
    return int(row["erased_at_s"]) if row else 0


def erase_locked(tx, account: str, now_ms: int | None = None) -> bool:
    """erase_account's work, inside a transaction that already holds the account's lock."""
    now_s = (now_ms if now_ms is not None else int(time.time() * 1000)) // 1000
    tx.execute("INSERT INTO coin_erased (account, erased_at_s) VALUES (?, ?)"
               " ON CONFLICT (account) DO UPDATE SET erased_at_s = GREATEST(coin_erased.erased_at_s, EXCLUDED.erased_at_s)",
               (account, now_s))
    erased = tx.execute("DELETE FROM coin_ledger WHERE account = ?", (account,)).rowcount
    tx.execute("UPDATE coin_ledger SET counterpart = NULL WHERE counterpart = ?", (account,))
    for table in ACCOUNT_TABLES:
        erased += tx.execute(f"DELETE FROM {table} WHERE account = ?", (account,)).rowcount
    return erased > 0
