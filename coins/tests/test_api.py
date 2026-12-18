import time

import pytest

from coins import ledger
from coins.tests.conftest import Device

W = ledger.WELCOME_AMOUNT
LATER = int(time.time()) + 3600  # the iat of a token the bot signs after an erase made now


def watch(client, who, block, seconds=600):
    return client.post("/watch", json={"blockId": block, "seconds": seconds}, headers=who["headers"])


def test_requires_a_session(client):
    assert client.get("/balance").status_code == 401
    assert client.post("/watch", json={"blockId": "x" * 8, "seconds": 60}).status_code == 401


def test_login_gives_the_welcome_coins(client, login):
    ana = login(1)
    r = client.get("/balance", headers=ana["headers"])
    assert r.status_code == 200
    assert r.json()["balance"] == ledger.WELCOME_AMOUNT and r.json()["capToday"] == 20 and r.json()["account"] == ana["account"]


def test_bad_token_and_bad_proof_are_refused(client, make_token):
    dev = Device()
    ch = client.post("/session/challenge").json()["challenge"]
    r = client.post("/session", json={"token": "nope", "challenge": ch, "deviceKey": dev.public, "signature": dev.sign(ch)})
    assert r.status_code == 401 and r.json()["detail"] == "bad_token"
    ch = client.post("/session/challenge").json()["challenge"]
    r = client.post("/session", json={"token": make_token(1), "challenge": ch, "deviceKey": dev.public, "signature": "AAAA"})
    assert r.status_code == 401 and r.json()["detail"] == "bad_proof"


def test_a_stolen_token_with_another_key_is_refused(client, make_token):
    first, thief = Device(), Device()
    for dev, expected in ((first, 200), (thief, 401)):
        ch = client.post("/session/challenge").json()["challenge"]
        r = client.post("/session", json={"token": make_token(7, "same-device"), "challenge": ch, "deviceKey": dev.public,
                                          "signature": dev.sign(ch)})
        assert r.status_code == expected


def test_watch_credits_and_replay_does_not(client, login):
    ana = login(1)
    assert watch(client, ana, "block-0001", 600).json()["credited"] == 1
    assert watch(client, ana, "block-0001", 600).json()["credited"] == 0
    assert watch(client, ana, "block-0002", 600).json()["credited"] == 1
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W + 2


def test_watch_rejects_bad_blocks(client, login):
    ana = login(1)
    assert watch(client, ana, "short", 60).status_code == 400
    assert watch(client, ana, "block-0002", 0).status_code == 400
    assert watch(client, ana, "block-0003", 601).status_code == 400


def test_give_moves_a_coin_and_shows_the_post_total(client, login):
    ana, ben = login(1), login(2)
    watch(client, ana, "block-0001", 600)
    r = client.post("/give", json={"to": ben["account"], "postId": "post-5"}, headers=ana["headers"])
    assert r.status_code == 200 and r.json() == {"balance": W, "postTotal": 1}
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W + 1
    assert client.get("/posts/post-5/total", headers=ben["headers"]).json()["total"] == 1


def test_give_errors(client, login, clean):
    ana, ben = login(1), login(2)
    clean.execute("DELETE FROM coin_ledger WHERE account = ?", (ana["account"],))  # a person with nothing
    r = client.post("/give", json={"to": ben["account"], "postId": "p"}, headers=ana["headers"])
    assert r.status_code == 400 and r.json()["detail"] == "no_balance"
    watch(client, ana, "block-0001", 600)
    r = client.post("/give", json={"to": ana["account"], "postId": "p"}, headers=ana["headers"])
    assert r.json()["detail"] == "self_gift"
    r = client.post("/give", json={"to": "zz", "postId": "p"}, headers=ana["headers"])
    assert r.json()["detail"] == "unknown_account"


def test_a_purchase_pays_the_author_once(client, login):
    ana, ben = login(1), login(2)
    r = client.post("/purchase", json={"to": ben["account"], "itemId": "theme:theme-a:neon", "price": 30}, headers=ana["headers"])
    assert r.status_code == 200 and r.json() == {"balance": W - 30, "alreadyOwned": False}
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W + 30
    again = client.post("/purchase", json={"to": ben["account"], "itemId": "theme:theme-a:neon", "price": 30}, headers=ana["headers"])
    assert again.json() == {"balance": W - 30, "alreadyOwned": True}  # nothing more charged
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W + 30
    assert client.get("/purchases", headers=ana["headers"]).json() == {"items": ["theme:theme-a:neon"]}
    assert client.get("/purchases", headers=ben["headers"]).json() == {"items": []}


def test_purchase_errors(client, login):
    ana, ben = login(1), login(2)
    def buy(**o):
        body = {"to": ben["account"], "itemId": "theme:p:t", "price": 10, **o}
        return client.post("/purchase", json=body, headers=ana["headers"])
    assert buy(price=W + 1).json()["detail"] == "no_balance"
    assert buy(price=0).json()["detail"] == "bad_price"
    assert buy(price=ledger.MAX_PRICE + 1).json()["detail"] == "bad_price"
    assert buy(price=True).json()["detail"] == "bad_price"
    assert buy(itemId="bad item!").json()["detail"] == "bad_item"
    assert buy(to="zz").json()["detail"] == "unknown_account"
    assert buy(to=ana["account"]).json()["detail"] == "self_purchase"
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W  # nothing moved
    assert client.post("/purchase", json={"to": ben["account"], "itemId": "theme:p:t", "price": 10}).status_code == 401


def test_the_welcome_gift_is_given_once_and_announced_once(client, login):
    ana = login(1)
    assert client.get("/gift", headers=ana["headers"]).json() == {"gift": {"id": ledger.WELCOME_ID, "amount": W}}
    login(1)  # signing in again gives nothing more
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W
    assert client.post("/gift/seen", json={"id": ledger.WELCOME_ID}, headers=ana["headers"]).json() == {"ok": True}
    assert client.post("/gift/seen", json={"id": ledger.WELCOME_ID}, headers=ana["headers"]).status_code == 200  # a repeat is fine
    assert client.get("/gift", headers=ana["headers"]).json() == {"gift": None}
    assert client.post("/gift/seen", json={"id": ""}, headers=ana["headers"]).status_code == 400


def ledger_rows(client, account):
    db = client.app.state.db
    return db.execute("SELECT kind, amount, counterpart FROM coin_ledger WHERE account = ? ORDER BY id", (account,)).fetchall()


def count(client, table, account):
    return client.app.state.db.execute(f"SELECT COUNT(*) FROM {table} WHERE account = ?", (account,)).fetchone()[0]


def test_delete_erases_the_account_and_its_sessions(client, login):
    ana = login(1)
    assert watch(client, ana, "block-0001", 600).json()["credited"] == 1
    assert client.post("/gift/seen", json={"id": ledger.WELCOME_ID}, headers=ana["headers"]).status_code == 200
    r = client.post("/account/delete", json={}, headers=ana["headers"])
    assert r.status_code == 200 and r.json() == {"deleted": True}
    for table in ("coin_ledger", "coin_blocks", "coin_daily", "coin_devices", "coin_sessions", "coin_notices"):
        assert count(client, table, ana["account"]) == 0, table
    assert count(client, "coin_welcome_given", ana["account"]) == 1  # the only thing kept: it got the welcome gift
    assert client.get("/balance", headers=ana["headers"]).status_code == 401


def test_after_an_erase_old_tokens_open_nothing_and_a_new_link_starts_afresh(client, login):
    """The person's other devices keep their gate tokens (they never expire): signing in with one must not bring the erased
    account back. A token the bot signs after the erase (Telegram linked again) starts an empty account, with no second
    welcome gift."""
    ana = login(1)
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W
    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 200
    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 401  # the session went with it
    with pytest.raises(AssertionError, match="account_erased"):
        login(1)  # a device that still holds a token from before the erase
    assert count(client, "coin_devices", ana["account"]) == 0 and count(client, "coin_ledger", ana["account"]) == 0
    again = login(1, iat=LATER)
    assert again["account"] == ana["account"]
    assert client.get("/balance", headers=again["headers"]).json()["balance"] == 0
    assert client.get("/gift", headers=again["headers"]).json() == {"gift": None}
    assert client.post("/account/delete", json={}, headers=again["headers"]).status_code == 200
    with pytest.raises(AssertionError, match="account_erased"):
        login(1)  # still refused after a second erase


def test_delete_refuses_a_missing_wrong_or_expired_session(client, login):
    ana = login(1)
    assert client.post("/account/delete", json={}).status_code == 401
    assert client.post("/account/delete", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
    client.app.state.db.execute("UPDATE coin_sessions SET expires_at = 1")
    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 401
    assert count(client, "coin_devices", ana["account"]) == 1
    assert ledger.balance(client.app.state.db, ana["account"]) == W


def test_delete_erases_received_gifts_and_anonymizes_given_ones(client, login):
    ana, ben, cai = login(1), login(2), login(3)
    assert client.post("/give", json={"to": ben["account"], "postId": "post-ben"}, headers=ana["headers"]).status_code == 200
    assert client.post("/give", json={"to": ana["account"], "postId": "post-ana"}, headers=ben["headers"]).status_code == 200
    assert client.post("/give", json={"to": ben["account"], "postId": "post-ben"}, headers=cai["headers"]).status_code == 200

    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 200

    assert ledger_rows(client, ana["account"]) == []
    # Ben keeps the coin Ana gave him (no longer naming her) and his coin to her stays spent, also without her name.
    assert ledger_rows(client, ben["account"]) == [
        {"kind": "gift", "amount": W, "counterpart": None},
        {"kind": "gift_in", "amount": 1, "counterpart": None},
        {"kind": "gift_out", "amount": -1, "counterpart": None},
        {"kind": "gift_in", "amount": 1, "counterpart": cai["account"]},
    ]
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W + 1
    assert client.get("/balance", headers=cai["headers"]).json()["balance"] == W - 1
    assert client.get("/posts/post-ben/total", headers=ben["headers"]).json()["total"] == 2
    assert client.get("/posts/post-ana/total", headers=ben["headers"]).json()["total"] == 0
    db = client.app.state.db
    assert db.execute("SELECT COUNT(*) FROM coin_ledger WHERE counterpart = ?", (ana["account"],)).fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM coin_sessions").fetchone()[0] == 2  # nobody else is signed out


def test_delete_erases_purchases_and_anonymizes_the_other_side(client, login):
    ana, ben = login(1), login(2)

    def buy(who, author, item, price):
        r = client.post("/purchase", json={"to": author["account"], "itemId": item, "price": price}, headers=who["headers"])
        assert r.status_code == 200, r.text

    buy(ana, ben, "theme:ben-plugin:neon", 30)  # Ana bought from Ben
    buy(ben, ana, "theme:ana-plugin:mar", 20)   # Ben bought from Ana

    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 200

    assert ledger_rows(client, ana["account"]) == []
    assert ledger_rows(client, ben["account"]) == [
        {"kind": "gift", "amount": W, "counterpart": None},
        {"kind": "buy_in", "amount": 30, "counterpart": None},
        {"kind": "buy_out", "amount": -20, "counterpart": None},
    ]
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W + 30 - 20
    assert client.get("/purchases", headers=ben["headers"]).json() == {"items": ["theme:ana-plugin:mar"]}  # Ben keeps what he bought
    again = login(1, iat=LATER)
    assert client.get("/purchases", headers=again["headers"]).json() == {"items": []}


def test_expired_sessions_and_challenges_are_swept_outside_sign_in(client, login):
    db = client.app.state.db
    ana = login(1)
    db.execute("INSERT INTO coin_sessions (key, account, device_hash, expires_at) VALUES ('old', ?, 'x', 1)", (ana["account"],))
    db.execute("INSERT INTO coin_challenges (challenge, expires_at) VALUES ('old-ch', 1)")
    login(2)  # the sweep ran at the first challenge and waits a minute: these stay for now, and nothing breaks
    assert db.execute("SELECT COUNT(*) FROM coin_sessions WHERE key = 'old'").fetchone()[0] == 1
    assert client.get("/balance", headers={"Authorization": "Bearer old"}).status_code == 401  # expired is refused anyway
    from coins import main as coins_main
    coins_main.SWEEP_EVERY_SECONDS = 0
    try:
        login(3)
    finally:
        coins_main.SWEEP_EVERY_SECONDS = 60
    assert db.execute("SELECT COUNT(*) FROM coin_sessions WHERE key = 'old'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM coin_challenges WHERE challenge = 'old-ch'").fetchone()[0] == 0
    assert client.get("/balance", headers=ana["headers"]).status_code == 200  # live sessions untouched


def test_many_sign_ins_at_once_all_work(client, make_token):
    """Sign-ins at the same time, some of the same account, with expired rows around: none deadlocks or fails."""
    import threading
    from coins import main as coins_main
    db = client.app.state.db
    for i in range(200):
        db.execute("INSERT INTO coin_sessions (key, account, device_hash, expires_at) VALUES (?, 'gone', 'x', 1)", (f"old-{i}",))
    coins_main.SWEEP_EVERY_SECONDS = 0
    devices = {tg: Device() for tg in range(1, 7)}
    results = []

    def sign_in(tg):
        dev = devices[tg]
        ch = client.post("/session/challenge", headers={"cf-connecting-ip": f"10.0.0.{tg}"}).json()["challenge"]
        r = client.post("/session", headers={"cf-connecting-ip": f"10.0.0.{tg}"},
                        json={"token": make_token(tg, f"dev-{tg}"), "challenge": ch, "deviceKey": dev.public, "signature": dev.sign(ch)})
        results.append(r.status_code)

    try:
        threads = [threading.Thread(target=sign_in, args=(1 + i % 6,)) for i in range(24)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        coins_main.SWEEP_EVERY_SECONDS = 60
    assert results == [200] * 24
    assert db.execute("SELECT COUNT(*) FROM coin_devices").fetchone()[0] == 6
    assert db.execute("SELECT COALESCE(SUM(amount), 0) FROM coin_ledger").fetchone()[0] == 6 * W  # one welcome gift each


def proof_body(client, make_token, dev, tg, device_hash, iat=1):
    """What the app sends to erase without a session: the same proof /session takes."""
    ch = client.post("/session/challenge").json()["challenge"]
    return {"token": make_token(tg, device_hash, iat), "challenge": ch, "deviceKey": dev.public, "signature": dev.sign(ch),
            "author": "", "codeHash": ""}


def sign_in_on(client, make_token, tg, device_hash, dev=None):
    dev = dev or Device()
    r = client.post("/session", json=proof_body(client, make_token, dev, tg, device_hash))
    return r


def test_delete_by_proof_erases_a_full_account_from_a_new_device(client, make_token):
    from coins import auth
    for i in range(auth.MAX_DEVICES):
        assert sign_in_on(client, make_token, 1, f"dev-{i}").status_code == 200
    new_dev = Device()
    assert sign_in_on(client, make_token, 1, "dev-new", new_dev).status_code == 403  # what the app hit on the emulator
    account = auth.account_id(b"test-secret", 1)
    assert ledger.balance(client.app.state.db, account) == W
    r = client.post("/account/delete", json=proof_body(client, make_token, new_dev, 1, "dev-new"))
    assert r.status_code == 200 and r.json() == {"deleted": True}
    for table in ("coin_ledger", "coin_devices", "coin_sessions", "coin_notices"):
        assert count(client, table, account) == 0, table
    assert count(client, "coin_welcome_given", account) == 1
    # Not bound by the erase, and a repeat is fine.
    r = client.post("/account/delete", json=proof_body(client, make_token, new_dev, 1, "dev-new"))
    assert r.status_code == 200 and r.json() == {"deleted": False}


def test_delete_by_proof_of_an_account_that_never_existed(client, make_token):
    r = client.post("/account/delete", json=proof_body(client, make_token, Device(), 99, "dev-99"))
    assert r.status_code == 200 and r.json() == {"deleted": False}
    assert client.app.state.db.execute("SELECT COUNT(*) FROM coin_devices").fetchone()[0] == 0


def test_delete_by_proof_refuses_a_bad_signature_a_bad_token_and_a_spent_challenge(client, login, make_token):
    ana = login(1)
    dev = Device()
    body = proof_body(client, make_token, dev, 1, "dev-x")
    r = client.post("/account/delete", json={**body, "signature": Device().sign(body["challenge"])})
    assert r.status_code == 401 and r.json()["detail"] == "bad_proof"
    body = proof_body(client, make_token, dev, 1, "dev-x")
    r = client.post("/account/delete", json={**body, "token": "nope"})
    assert r.status_code == 401 and r.json()["detail"] == "bad_token"
    body = proof_body(client, make_token, dev, 1, "dev-x")
    assert client.post("/session", json=body).status_code == 200  # the challenge is spent here
    r = client.post("/account/delete", json=body)  # the same proof replayed
    assert r.status_code == 401 and r.json()["detail"] == "bad_proof"
    assert ledger.balance(client.app.state.db, ana["account"]) == W  # nothing erased


def test_delete_by_proof_refuses_a_copied_token_with_another_key(client, login, make_token):
    """The token for a device already bound to an install's key, sent with some other key: refused, as /session refuses it."""
    ana = login(1)  # binds dev-1 to its key
    r = client.post("/account/delete", json=proof_body(client, make_token, Device(), 1, "dev-1"))
    assert r.status_code == 401 and r.json()["detail"] == "device_key_mismatch"
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W
    # A token the bot signed after the binding (a reinstall) may erase, as it may sign in.
    r = client.post("/account/delete", json=proof_body(client, make_token, Device(), 1, "dev-1", iat=2))
    assert r.status_code == 200 and r.json() == {"deleted": True}


def test_delete_with_a_bearer_wins_over_a_proof(client, login, make_token):
    ana, ben = login(1), login(2)
    body = proof_body(client, make_token, Device(), 2, "dev-other")
    r = client.post("/account/delete", json=body, headers=ana["headers"])
    assert r.status_code == 200 and r.json() == {"deleted": True}
    assert count(client, "coin_ledger", ana["account"]) == 0
    assert client.get("/balance", headers=ben["headers"]).json()["balance"] == W  # the proof's account is untouched
    r = client.post("/account/delete", json=body, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["detail"] == "no_session"


def test_a_proof_delete_with_a_token_from_before_the_erase_is_a_harmless_200(client, login, make_token):
    """The deleting device retries with its old token: 200 {"deleted": false}. And if the person linked again meanwhile, that
    old token must not erase the new account."""
    dev = Device()
    assert sign_in_on(client, make_token, 1, "dev-tv", dev).status_code == 200
    r = client.post("/account/delete", json=proof_body(client, make_token, dev, 1, "dev-tv"))
    assert r.status_code == 200 and r.json() == {"deleted": True}
    r = client.post("/account/delete", json=proof_body(client, make_token, dev, 1, "dev-tv"))
    assert r.status_code == 200 and r.json() == {"deleted": False}
    r = client.post("/session", json=proof_body(client, make_token, dev, 1, "dev-tv"))
    assert r.status_code == 401 and r.json()["detail"] == "account_erased"
    fresh = login(1, iat=LATER)
    assert client.post("/watch", json={"blockId": "block-new1", "seconds": 600}, headers=fresh["headers"]).json()["credited"] == 1
    r = client.post("/account/delete", json=proof_body(client, make_token, dev, 1, "dev-tv"))
    assert r.status_code == 200 and r.json() == {"deleted": False}
    assert client.get("/balance", headers=fresh["headers"]).json()["balance"] == 1  # the new account is untouched


def test_tokens_without_a_telegram_id_are_refused_cleanly(client, bot_key):
    """Kinobot's Play review code (and tokens from before 2026-10-23) carry no tg: coins has no account for them."""
    import json
    from coins.tests.conftest import b64url
    dev = Device()
    payload = {"app": "com.arkiv.player.light", "device": "dev-review", "iat": 5, "sub": "x"}
    head = b64url(json.dumps(payload).encode())
    token = head + "." + b64url(bot_key.sign(head.encode("ascii")))
    for path in ("/session", "/account/delete"):
        ch = client.post("/session/challenge").json()["challenge"]
        r = client.post(path, json={"token": token, "challenge": ch, "deviceKey": dev.public, "signature": dev.sign(ch)})
        assert r.status_code == 401 and r.json()["detail"] == "bad_token", path
    assert client.app.state.db.execute("SELECT COUNT(*) FROM coin_devices").fetchone()[0] == 0
