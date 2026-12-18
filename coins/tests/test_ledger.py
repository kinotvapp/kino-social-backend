import threading

import pytest

from coins import ledger
from coins.ledger import CoinsError

DAY = 86_400_000
A = "a" * 64
B = "b" * 64


def give_balance(db, account, coins):
    """Seed a balance directly in the ledger (earning is capped per day, so it cannot give an exact amount quickly)."""
    db.execute("INSERT INTO coin_ledger (account, amount, kind, created_at) VALUES (?, ?, 'seed', ?)", (account, coins, 1))


def test_watch_credits_one_coin_per_ten_minutes(clean):
    credited, earned = ledger.credit_watch(clean, A, "b1", 1500, 5 * DAY)
    assert (credited, earned) == (2, 2)
    assert ledger.balance(clean, A) == 2


def test_replayed_block_credited_once(clean):
    ledger.credit_watch(clean, A, "same", 600, 5 * DAY)
    credited, _ = ledger.credit_watch(clean, A, "same", 600, 5 * DAY)
    assert credited == 0
    assert ledger.balance(clean, A) == 1


def test_cap_is_20_per_utc_day(clean):
    ledger.credit_watch(clean, A, "big", 600 * 50, 5 * DAY)
    assert ledger.balance(clean, A) == 20
    credited, earned = ledger.credit_watch(clean, A, "more", 6000, 5 * DAY + 1000)
    assert credited == 0 and earned == 20
    credited, _ = ledger.credit_watch(clean, A, "next-day", 600, 6 * DAY)
    assert credited == 1


def test_fraction_carries_within_the_day_and_resets_at_midnight(clean):
    ledger.credit_watch(clean, A, "f1", 540, 5 * DAY)
    credited, _ = ledger.credit_watch(clean, A, "f2", 540, 5 * DAY + 1)
    assert credited == 1
    ledger.credit_watch(clean, A, "f3", 540, 5 * DAY + 2)
    credited, _ = ledger.credit_watch(clean, A, "f4", 60, 6 * DAY)
    assert credited == 0  # the 540 s left of day 5 is dropped at midnight


def test_cap_holds_with_concurrent_blocks(clean):
    def report(i):
        ledger.credit_watch(clean, A, f"c{i}", 6000, 5 * DAY)

    threads = [threading.Thread(target=report, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert ledger.balance(clean, A) == 20


def test_gift_moves_one_coin_in_one_transaction(clean):
    give_balance(clean, A, 3)
    assert ledger.give(clean, A, B, "post-9", 7 * DAY) == 2
    assert ledger.balance(clean, B) == 1
    assert ledger.balance(clean, A) == 2
    assert ledger.post_total(clean, "post-9") == 1


def test_cannot_give_without_balance(clean):
    with pytest.raises(CoinsError) as e:
        ledger.give(clean, A, B, "p", 7 * DAY)
    assert e.value.code == "no_balance"
    assert ledger.balance(clean, B) == 0


def test_cannot_give_to_self(clean):
    give_balance(clean, A, 1)
    with pytest.raises(CoinsError) as e:
        ledger.give(clean, A, A, "p", 7 * DAY)
    assert e.value.code == "self_gift"


def test_cannot_give_to_a_malformed_account(clean):
    give_balance(clean, A, 1)
    with pytest.raises(CoinsError) as e:
        ledger.give(clean, A, "not-an-account", "p", 7 * DAY)
    assert e.value.code == "unknown_account"


def test_concurrent_gifts_never_overspend(clean):
    give_balance(clean, A, 2)
    results = []

    def go():
        try:
            ledger.give(clean, A, B, "p", 7 * DAY)
            results.append("ok")
        except CoinsError as e:
            results.append(e.code)

    threads = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 2
    assert ledger.balance(clean, A) == 0
    assert ledger.balance(clean, B) == 2


def test_two_purchases_of_the_same_item_at_once_charge_once(clean):
    give_balance(clean, A, 100)
    results = []

    def buy():
        results.append(ledger.purchase(clean, A, B, "theme:p:t", 40, 5 * DAY))

    threads = [threading.Thread(target=buy) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(owned for _, owned in results) == [False] + [True] * 5
    assert ledger.balance(clean, A) == 60 and ledger.balance(clean, B) == 40


def test_the_welcome_gift_is_once(clean):
    assert ledger.grant_welcome(clean, A, 5 * DAY) is True
    assert ledger.grant_welcome(clean, A, 6 * DAY) is False
    assert ledger.balance(clean, A) == ledger.WELCOME_AMOUNT


def test_erase_account_is_idempotent_and_leaves_others_alone(clean):
    give_balance(clean, A, 3)
    ledger.give(clean, A, B, "post", 2)
    clean.execute("INSERT INTO coin_devices (account, device_hash, device_key, created_at) VALUES (?, 'd', 'k', 1)", (B,))
    assert ledger.erase_account(clean, A) is True
    assert ledger.balance(clean, A) == 0
    assert ledger.balance(clean, B) == 1
    assert ledger.erase_account(clean, A) is False
    assert ledger.erase_account(clean, "c" * 64) is False
    assert clean.execute("SELECT COUNT(*) FROM coin_devices WHERE account = ?", (B,)).fetchone()[0] == 1


def test_the_welcome_gift_is_not_given_again_after_an_erase(clean):
    assert ledger.grant_welcome(clean, A, 5 * DAY) is True
    ledger.erase_account(clean, A)
    assert ledger.grant_welcome(clean, A, 6 * DAY) is False
    assert ledger.balance(clean, A) == 0


def test_the_schema_backfills_the_welcome_marker_from_gifts_given_before_it(clean):
    """Accounts that got the gift before coin_welcome_given existed: the schema run at start-up records them, so they cannot
    erase and collect it again either."""
    from coins import db as coins_db
    clean.execute("INSERT INTO coin_ledger (account, amount, kind, context_id, created_at) VALUES (?, ?, 'gift', ?, 7)",
                  (A, ledger.WELCOME_AMOUNT, ledger.WELCOME_ID))
    clean.execute("INSERT INTO coin_ledger (account, amount, kind, context_id, created_at) VALUES (?, 5, 'gift', 'other', 8)", (B,))
    assert clean.execute("SELECT COUNT(*) FROM coin_welcome_given").fetchone()[0] == 0
    for _ in range(2):  # every start-up runs it; the second run changes nothing
        with clean.pool.connection() as conn:
            conn.execute(coins_db.SCHEMA)
    assert clean.execute("SELECT account, created_at FROM coin_welcome_given").fetchall() == [{"account": A, "created_at": 7}]
    ledger.erase_account(clean, A)
    assert ledger.grant_welcome(clean, A, 9) is False
    assert ledger.grant_welcome(clean, B, 9) is True


def test_the_welcome_backfill_is_skipped_once_the_marker_has_rows(clean):
    from coins import db as coins_db
    clean.execute("INSERT INTO coin_welcome_given (account, created_at) VALUES (?, 1)", (B,))
    clean.execute("INSERT INTO coin_ledger (account, amount, kind, context_id, created_at) VALUES (?, ?, 'gift', ?, 7)",
                  (A, ledger.WELCOME_AMOUNT, ledger.WELCOME_ID))
    with clean.pool.connection() as conn:
        conn.execute(coins_db.SCHEMA)
        plan = "\n".join(r[0] for r in conn.execute(
            "EXPLAIN SELECT account, MIN(created_at) FROM coin_ledger WHERE kind = 'gift' AND context_id = 'welcome-100'"
            " AND NOT EXISTS (SELECT 1 FROM coin_welcome_given) GROUP BY account").fetchall())
    assert clean.execute("SELECT account FROM coin_welcome_given").fetchall() == [{"account": B}]
    assert "One-Time Filter" in plan  # decided once, before any ledger row is read
    assert ledger.grant_welcome(clean, A, 9) is False  # the ledger row still counts


def test_every_lookup_of_an_account_erase_can_use_an_index(clean):
    """On the live ledger (1.6M rows) a scan made the erase slower than the app waits: each statement must have an index."""
    statements = [("UPDATE coin_ledger SET counterpart = NULL WHERE counterpart = %s", (A,)),
                  ("DELETE FROM coin_ledger WHERE account = %s", (A,))]
    statements += [(f"DELETE FROM {table} WHERE account = %s", (A,)) for table in ledger.ACCOUNT_TABLES]
    with clean.pool.connection() as conn, conn.transaction():
        conn.execute("SET LOCAL enable_seqscan = off")
        for sql, params in statements:
            plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + sql, params).fetchall())
            assert "Seq Scan" not in plan, (sql, plan)


def test_an_erase_is_recorded_in_token_seconds_and_never_moves_back(clean):
    assert ledger.erased_at_s(clean, A) == 0
    ledger.erase_account(clean, A, 5_000_000)
    assert ledger.erased_at_s(clean, A) == 5000
    ledger.erase_account(clean, A, 9_000_000)
    assert ledger.erased_at_s(clean, A) == 9000
    ledger.erase_account(clean, A, 7_000_000)  # a clock step back keeps the later one
    assert ledger.erased_at_s(clean, A) == 9000
    assert ledger.erased_at_s(clean, B) == 0
