"""Kino coins HTTP API. Sessions work like Kino Social's; the rest is /balance, /watch, /give, /purchase, /gift and
/account/delete (see ledger.py for the rules)."""
import os
import time

from fastapi import Depends, FastAPI, HTTPException, Request

from coins import auth, db as coins_db, ledger

LOGIN_PER_HOUR = 30
GIVE_PER_MINUTE = 60
BUY_PER_MINUTE = 30
MAX_BLOCK_SECONDS = 600
SWEEP_EVERY_SECONDS = 60
SWEEP_BATCH = 5000


class _Limiter:
    """A small in-process counter per (key, bucket): enough for one process; a shared limiter is a later concern."""

    def __init__(self):
        self.hits: dict[tuple, list[float]] = {}

    def allow(self, key: str, bucket: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        hits = [t for t in self.hits.get((key, bucket), []) if now - t < window]
        if len(hits) >= limit:
            self.hits[(key, bucket)] = hits
            return False
        hits.append(now)
        self.hits[(key, bucket)] = hits
        return True


def current_account(request: Request) -> str:
    header = request.headers.get("authorization", "")
    key = header[7:].strip() if header.lower().startswith("bearer ") else ""
    row = None
    if key:
        row = request.app.state.db.execute(
            "SELECT account FROM coin_sessions WHERE key = ? AND expires_at > ?", (key, coins_db.now_ms())).fetchone()
    if row is None:
        raise HTTPException(401, "no_session")
    return row["account"]


def load_secret(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) >= 32:
            return data
    except FileNotFoundError:
        pass
    raise RuntimeError("the account secret file is missing: it must equal Kino Social's secret so account ids match")


def create_app(database, *, public_key_b64: str = auth.PUBLIC_KEY_B64, secret: bytes) -> FastAPI:
    app = FastAPI(title="Kino coins")
    app.state.db = coins_db.connect(database) if isinstance(database, str) else database
    app.state.public_key_b64 = public_key_b64
    app.state.secret = secret
    limiter = _Limiter()

    swept = {"at": float("-inf")}

    def _sweep_expired(now: int) -> None:
        """Expired challenges and sessions, at most once a minute per process and outside any sign-in's transaction. Each sign-in
        used to delete every expired row itself, inside its transaction: two at once deleted the same rows in different orders and
        deadlocked, holding pool connections. SKIP LOCKED leaves rows another sweep holds to the next one. An expired row left a
        while is harmless: both lookups check expires_at."""
        if time.monotonic() - swept["at"] < SWEEP_EVERY_SECONDS:
            return
        swept["at"] = time.monotonic()
        for table, key in (("coin_challenges", "challenge"), ("coin_sessions", "key")):
            app.state.db.execute(f"DELETE FROM {table} WHERE {key} IN (SELECT {key} FROM {table} WHERE expires_at <= ?"
                                 f" LIMIT {SWEEP_BATCH} FOR UPDATE SKIP LOCKED)", (now,))

    @app.get("/health")
    def health():
        return {"ok": True}

    def _login_gate(request: Request) -> None:
        ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
        if not limiter.allow(ip, "login", LOGIN_PER_HOUR, 3600):
            raise HTTPException(429, "rate_limited")

    @app.post("/session/challenge")
    def challenge(request: Request):
        _login_gate(request)
        now = coins_db.now_ms()
        _sweep_expired(now)
        value = auth.new_challenge()
        app.state.db.execute("INSERT INTO coin_challenges (challenge, expires_at) VALUES (?, ?)", (value, now + auth.CHALLENGE_MS))
        return {"challenge": value, "expiresAt": now + auth.CHALLENGE_MS}

    def _proof(body: dict, now: int) -> tuple[int, str, str, int]:
        """The sign-in proof: a fresh challenge (spent here, once), the bot's gate token and the install's signature over the
        challenge. Returns (telegram id, device hash, device key, token iat); 401 bad_token / bad_proof otherwise."""
        challenge_value = body.get("challenge")
        spent = isinstance(challenge_value, str) and app.state.db.execute(
            "DELETE FROM coin_challenges WHERE challenge = ? AND expires_at > ?", (challenge_value, now)).rowcount == 1
        who = auth.verify_gate_token(body.get("token"), app.state.public_key_b64)
        if who is None:
            raise HTTPException(401, "bad_token")
        if not spent or not auth.verify_device_signature(body.get("deviceKey"), body.get("signature"), challenge_value,
                                                         body.get("author", ""), body.get("codeHash", "")):
            raise HTTPException(401, "bad_proof")
        tg, device_hash = who
        return tg, device_hash, body["deviceKey"], auth.token_iat(body["token"])

    @app.post("/session")
    def session(body: dict, request: Request):
        _login_gate(request)
        conn = app.state.db
        now = coins_db.now_ms()
        tg, device_hash, device_key, iat = _proof(body, now)
        account = auth.account_id(app.state.secret, tg)
        with conn.transaction() as tx:
            ledger.lock_account(tx, account)  # two sign-ins of one account at once take turns instead of racing on coin_devices
            # An erased account stays erased: a token the bot signed before the erase (the person's other devices still hold
            # theirs, and tokens never expire) opens nothing. Linking Telegram again signs a newer one, which starts afresh.
            if iat <= ledger.erased_at_s(tx, account):
                raise HTTPException(401, "account_erased")
            bound = tx.execute("SELECT device_key, bound_iat FROM coin_devices WHERE account = ? AND device_hash = ?",
                               (account, device_hash)).fetchone()
            if bound is None:
                if tx.execute("SELECT COUNT(*) FROM coin_devices WHERE account = ?", (account,)).fetchone()[0] >= auth.MAX_DEVICES:
                    raise HTTPException(403, "too_many_devices")
                tx.execute("INSERT INTO coin_devices (account, device_hash, device_key, created_at, bound_iat) VALUES (?, ?, ?, ?, ?)",
                           (account, device_hash, device_key, now, iat))
            elif bound["device_key"] != device_key:
                # A reinstall wipes the Keystore key but not the device hash: only a token the bot signed after the binding moves it.
                if iat <= bound["bound_iat"]:
                    raise HTTPException(401, "device_key_mismatch")
                tx.execute("UPDATE coin_devices SET device_key = ?, bound_iat = ? WHERE account = ? AND device_hash = ?",
                           (device_key, iat, account, device_hash))
                tx.execute("DELETE FROM coin_sessions WHERE account = ? AND device_hash = ?", (account, device_hash))
            elif iat > bound["bound_iat"]:
                tx.execute("UPDATE coin_devices SET bound_iat = ? WHERE account = ? AND device_hash = ?", (iat, account, device_hash))
            key = auth.new_session_key()
            tx.execute("INSERT INTO coin_sessions (key, account, device_hash, expires_at) VALUES (?, ?, ?, ?)",
                       (key, account, device_hash, now + auth.SESSION_MS))
        # The welcome gift: every new account, and every old one the next time it signs in, once.
        ledger.grant_welcome(app.state.db, account, now)
        return {"session": key, "account": account}

    @app.get("/balance")
    def balance(account=Depends(current_account)):
        now = coins_db.now_ms()
        return {"balance": ledger.balance(app.state.db, account), "earnedToday": ledger.earned_today(app.state.db, account, now),
                "capToday": ledger.DAILY_CAP, "account": account}

    @app.post("/watch")
    def watch(body: dict, account=Depends(current_account)):
        block_id, seconds = body.get("blockId"), body.get("seconds")
        if (not isinstance(block_id, str) or not 8 <= len(block_id) <= 64 or not isinstance(seconds, int)
                or isinstance(seconds, bool) or not 1 <= seconds <= MAX_BLOCK_SECONDS):
            raise HTTPException(400, "bad_block")
        credited, earned = ledger.credit_watch(app.state.db, account, block_id, seconds, coins_db.now_ms())
        return {"credited": credited, "earnedToday": earned, "balance": ledger.balance(app.state.db, account)}

    @app.post("/give")
    def give(body: dict, account=Depends(current_account)):
        if not limiter.allow(account, "give", GIVE_PER_MINUTE, 60):
            raise HTTPException(429, "rate_limited")
        context = body.get("postId")
        if not isinstance(context, str) or not 1 <= len(context) <= 64:
            raise HTTPException(400, "bad_post")
        try:
            left = ledger.give(app.state.db, account, body.get("to"), context, coins_db.now_ms())
        except ledger.CoinsError as e:
            raise HTTPException(400, e.code)
        return {"balance": left, "postTotal": ledger.post_total(app.state.db, context)}

    @app.post("/purchase")
    def purchase(body: dict, account=Depends(current_account)):
        if not limiter.allow(account, "purchase", BUY_PER_MINUTE, 60):
            raise HTTPException(429, "rate_limited")
        try:
            left, owned = ledger.purchase(app.state.db, account, body.get("to"), body.get("itemId"), body.get("price"), coins_db.now_ms())
        except ledger.CoinsError as e:
            raise HTTPException(400, e.code)
        return {"balance": left, "alreadyOwned": owned}

    @app.get("/purchases")
    def purchases(account=Depends(current_account)):
        return {"items": ledger.purchased(app.state.db, account)}

    @app.get("/gift")
    def gift(account=Depends(current_account)):
        return {"gift": ledger.pending_gift(app.state.db, account)}

    @app.post("/gift/seen")
    def gift_seen(body: dict, account=Depends(current_account)):
        notice = body.get("id")
        if not isinstance(notice, str) or not 1 <= len(notice) <= 64:
            raise HTTPException(400, "bad_gift")
        ledger.mark_gift_seen(app.state.db, account, notice, coins_db.now_ms())
        return {"ok": True}

    @app.post("/account/delete")
    def delete_account(request: Request, body: dict | None = None):
        """The app's "Borrar mi cuenta": erases the account (see ledger.erase_account). Two ways to say whose:
        - a session bearer, as on /balance (it wins when both are sent);
        - no bearer, and the sign-in proof /session takes in the body ({token, challenge, deviceKey, signature, author,
          codeHash}). It never binds the device and the device cap does not apply, so a person whose account is full can
          still erase it from a new install. A device already bound to another key is refused as /session refuses it.
        200 {"deleted": bool}: false when there was nothing to erase, so a repeat is fine. Every erase is recorded: from then on
        /session refuses tokens signed before it (401 account_erased)."""
        if request.headers.get("authorization", "").lower().startswith("bearer "):
            return {"deleted": ledger.erase_account(app.state.db, current_account(request))}
        _login_gate(request)
        now = coins_db.now_ms()
        tg, device_hash, device_key, iat = _proof(body or {}, now)
        account = auth.account_id(app.state.secret, tg)
        with app.state.db.transaction() as tx:
            ledger.lock_account(tx, account)
            # A token from before the last erase: its erase was done already (a retry), and whatever the account holds now was
            # made later, with a newer token, so it is not this token's to erase.
            if iat <= ledger.erased_at_s(tx, account):
                return {"deleted": False}
            bound = tx.execute("SELECT device_key, bound_iat FROM coin_devices WHERE account = ? AND device_hash = ?",
                               (account, device_hash)).fetchone()
            # A copied token with some other key must not erase what the install that holds the bound key owns.
            if bound is not None and bound["device_key"] != device_key and iat <= bound["bound_iat"]:
                raise HTTPException(401, "device_key_mismatch")
            return {"deleted": ledger.erase_locked(tx, account)}

    @app.get("/posts/{post_id}/total")
    def total(post_id: str, account=Depends(current_account)):
        return {"total": ledger.post_total(app.state.db, post_id)}

    return app


def _serve() -> FastAPI | None:
    if os.environ.get("KINO_COINS_SERVE") != "1":
        return None
    dsn = os.environ["KINO_COINS_DSN"]
    secret = load_secret(os.environ.get("KINO_COINS_ACCOUNT_SECRET", "data/secret.key"))
    return create_app(dsn, public_key_b64=os.environ.get("KINO_COINS_PUBLIC_KEY", auth.PUBLIC_KEY_B64), secret=secret)


app = _serve()
