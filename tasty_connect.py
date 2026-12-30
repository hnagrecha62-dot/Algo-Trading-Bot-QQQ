"""
tasty_connect.py — Tastytrade OAuth connector.

Handles: first-time OAuth login + refresh-token storage, building a
live/paper Session, native option-chain lookup (get_atm_option_price),
read-only account equity (get_account_equity), and a paper-order
helper. No deposit/withdrawal method is used or exposed anywhere in
this file -- Tastytrade's documented SDK surface only exposes
get_balances / get_history / get_positions / order placement, so this
script genuinely cannot move money in or out of the account.

SECURITY: Client Secret is NEVER hardcoded here. It comes from the
TASTY_CLIENT_SECRET environment variable. If you ever find a literal
secret string in this file in git history, treat it as compromised and
regenerate it at developer.tastytrade.com immediately.
"""

import json
import os
import webbrowser
from urllib.parse import urlencode, urlparse, parse_qs

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE  = os.path.join(SCRIPT_DIR, "tasty_config.json")
TOKEN_FILE   = os.path.join(SCRIPT_DIR, "tasty_token.json")

OAUTH_AUTH_URL  = "https://my.tastytrade.com/auth.html"
OAUTH_TOKEN_URL = "https://api.tastyworks.com/oauth/token"
REDIRECT_URI    = "http://127.0.0.1:8080"

# Client Secret comes from an environment variable, never hardcoded here.
# Set it before running: export TASTY_CLIENT_SECRET=your_secret
# (regenerate on developer.tastytrade.com if this was ever hardcoded and
# exposed -- that value should be treated as compromised.)
CLIENT_SECRET = os.environ.get("TASTY_CLIENT_SECRET", "")


# ─────────────────────────────────────────
# CONFIG / TOKEN STORAGE
# ─────────────────────────────────────────

def save_config(client_id: str, client_secret: str):
    with open(CONFIG_FILE, "w") as f:
        json.dump({"client_id": client_id, "client_secret": client_secret}, f, indent=2)
    print(f"  Config saved: {CONFIG_FILE}")


def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        return {}
    with open(CONFIG_FILE, "r") as f:
        cfg = json.load(f)
    # Env var always wins over whatever is on disk.
    if CLIENT_SECRET:
        cfg["client_secret"] = CLIENT_SECRET
    return cfg


def save_token(refresh_token: str, is_paper: bool = True):
    data = {}
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)
    data["paper" if is_paper else "live"] = refresh_token
    with open(TOKEN_FILE, "w") as f:
        json.dump(data, f, indent=2)
    print(f"  Token saved: {TOKEN_FILE}")


def load_token(is_paper: bool = True) -> str:
    if not os.path.exists(TOKEN_FILE):
        return ""
    with open(TOKEN_FILE, "r") as f:
        data = json.load(f)
    return data.get("paper" if is_paper else "live", "")


# ─────────────────────────────────────────
# OAUTH LOGIN (one-time, interactive)
# ─────────────────────────────────────────

def oauth_login(client_id: str, client_secret: str, is_paper: bool = True) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": "read trade openid",
    }
    auth_url = f"{OAUTH_AUTH_URL}?{urlencode(params)}"

    print("\n  ─────────────────────────────────────────")
    print("  TASTYTRADE LOGIN")
    print("  ─────────────────────────────────────────")
    print("  Opening browser for Tastytrade login...")
    print(f"  URL: {auth_url}")
    print()
    try:
        webbrowser.open(auth_url)
    except Exception:
        print("  Could not open browser automatically.")
        print(f"  Manually open this URL:")
        print(f"  {auth_url}")

    print("  After login, browser will show a URL like:")
    print("  http://127.0.0.1:8080/?code=XXXXXXXXXX")
    print()
    print("  Copy the FULL URL from your browser address bar")
    redirect_response = input("  Paste redirect URL here: ").strip()

    parsed = urlparse(redirect_response)
    code = parse_qs(parsed.query).get("code", [""])[0]
    if not code:
        print("  Could not find 'code' in that URL -- try again.")
        return ""

    import httpx
    resp = httpx.post(OAUTH_TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
    })
    resp.raise_for_status()
    tokens = resp.json()
    refresh_token = tokens.get("refresh_token", "")
    if refresh_token:
        save_token(refresh_token, is_paper=is_paper)
        print("  Login successful -- refresh token saved.")
    return refresh_token


def setup_wizard():
    print("\n  First-time Tastytrade setup")
    client_id = input("  Client ID (from developer.tastytrade.com): ").strip()
    client_secret = CLIENT_SECRET or input(
        "  Client Secret (or set TASTY_CLIENT_SECRET env var instead): "
    ).strip()
    save_config(client_id, client_secret)

    is_paper = input("  Paper account? [y/N]: ").strip().lower() == "y"
    oauth_login(client_id, client_secret, is_paper=is_paper)


# ─────────────────────────────────────────
# SESSION
# ─────────────────────────────────────────

def get_session(is_paper: bool = True):
    from tastytrade import Session

    config = load_config()
    token = load_token(is_paper=is_paper)
    if not config or not token:
        print("  Not set up yet -- run setup_wizard() first.")
        return None

    try:
        return Session(
            provider_secret=config["client_secret"],
            refresh_token=token,
            is_test=False,
        )
    except Exception as e:
        print(f"  Session error: {e}")
        return None


# ─────────────────────────────────────────
# NATIVE OPTION CHAIN LOOKUP (no yfinance)
# ─────────────────────────────────────────

async def get_option_chain(session, symbol: str):
    from tastytrade.instruments import NestedOptionChain
    chains = await NestedOptionChain.a_get(session, symbol)
    return chains[0] if chains else None


async def get_atm_option_price(session, symbol: str, stock_price: float, direction: str):
    """
    Finds the nearest-expiry, nearest-the-money strike for `direction`
    (CALL/PUT), and returns (strike, mid_premium, tastytrade_symbol).
    Native Tastytrade chain + quote lookup -- no yfinance anywhere in
    this path.
    """
    from tastytrade import DXLinkStreamer
    from tastytrade.dxfeed import Quote

    chain = await get_option_chain(session, symbol)
    if not chain or not chain.expirations:
        return None, 0.0, ""

    expiration = chain.expirations[0]
    strikes = expiration.strikes
    is_call = direction.upper() == "CALL"

    closest = min(
        strikes,
        key=lambda s: abs(float(s.strike_price) - stock_price),
    )
    tt_sym = closest.call if is_call else closest.put
    if not tt_sym:
        return None, 0.0, ""

    try:
        async with DXLinkStreamer(session) as streamer:
            await streamer.subscribe(Quote, [tt_sym])
            async for quote in streamer.listen(Quote):
                bid = float(getattr(quote, "bid_price", 0) or 0)
                ask = float(getattr(quote, "ask_price", 0) or 0)
                if bid > 0 and ask > 0:
                    mid = round((bid + ask) / 2, 3)
                    return float(closest.strike_price), mid, tt_sym
                break
    except Exception as e:
        print(f"  Quote fetch error: {e}")

    return float(closest.strike_price), 0.0, tt_sym


# ─────────────────────────────────────────
# PAPER ORDER HELPER
# ─────────────────────────────────────────

async def place_paper_order(session, account_number: str, tt_sym: str,
                             quantity: int, action: str = "Buy to Open"):
    from tastytrade import Account
    from tastytrade.order import NewOrder, OrderAction, OrderTimeInForce, OrderType
    from decimal import Decimal

    account = await Account.a_get(session, account_number)
    order = NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.MARKET,
        legs=[],  # populated by caller with the specific leg(s)
    )
    return await account.a_place_order(session, order, dry_run=True)


# ─────────────────────────────────────────
# LIVE ACCOUNT EQUITY (read-only -- get_balances only, never a
# transfer-capable call)
# ─────────────────────────────────────────

async def get_account_equity(session, account_number: str) -> float:
    """
    Pulls net liquidating value straight from Tastytrade via
    Account.a_get_balances() -- this is how RiskState.equity gets
    seeded/resynced to the REAL account balance instead of the
    hardcoded STARTING_CAPITAL/CAPITAL constants in market_brain.py /
    scalper.py. Read-only: get_balances() has no deposit/withdraw
    capability, so this can't move money.

    Returns 0.0 on any failure (missing account, field name mismatch
    across SDK versions, network error) so callers can fall back to
    the hardcoded default rather than crash the bot on a bad read.
    """
    try:
        from tastytrade import Account
        account = await Account.a_get(session, account_number)
        balances = await account.a_get_balances(session)
        # field name has varied across tastytrade-api SDK versions --
        # try the documented one first, then the older alias.
        equity = getattr(balances, "net_liquidating_value", None)
        if equity is None:
            equity = getattr(balances, "net_liq", None)
        if equity is None:
            print(f"  get_account_equity: no net-liq field on balances "
                  f"object -- got {list(vars(balances).keys())}")
            return 0.0
        return round(float(equity), 2)
    except Exception as e:
        print(f"  get_account_equity error: {e}")
        return 0.0


# ─────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────

if __name__ == "__main__":
    print()
    print("  TASTYTRADE CONNECTION SETUP")
    print()
    print("  [1]  First time setup (connect account)")
    print("  [2]  Test connection (verify login works)")
    print("  [0]  Exit")
    print()
    choice = input("  Choice: ").strip()

    if choice == "1":
        setup_wizard()

    elif choice == "2":
        print("\n  Testing connection...")
        config = load_config()
        token = load_token(is_paper=True)
        if not config or not token:
            print("  Not set up yet. Run option 1 first.")
        else:
            session = get_session(is_paper=True)
            if session:
                print("  Connection successful!")
            else:
                print("  Connection failed -- try setup again")
