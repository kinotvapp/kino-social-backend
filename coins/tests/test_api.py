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
