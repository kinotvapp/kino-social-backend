from coins import ledger
from coins.tests.conftest import Device

W = ledger.WELCOME_AMOUNT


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


def test_delete_twice_the_app_way_answers_200_and_gives_no_second_welcome(client, login):
    """The app retries a 401 by signing in again: that sign-in must work after an erase, must not give the welcome gift again,
    and the erase of the fresh, empty account is 200."""
    ana = login(1)
    assert client.get("/balance", headers=ana["headers"]).json()["balance"] == W
    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 200
    assert client.post("/account/delete", json={}, headers=ana["headers"]).status_code == 401
    again = login(1)
    assert again["account"] == ana["account"]
    assert client.get("/balance", headers=again["headers"]).json()["balance"] == 0
    assert client.get("/gift", headers=again["headers"]).json() == {"gift": None}
    assert client.post("/account/delete", json={}, headers=again["headers"]).status_code == 200
    assert client.get("/balance", headers=login(1)["headers"]).json()["balance"] == 0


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
    again = login(1)
    assert client.get("/purchases", headers=again["headers"]).json() == {"items": []}
