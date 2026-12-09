from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
import re
import asyncio
import logging
import requests
from typing import Dict, Any, Tuple
from datetime import datetime, timezone
from sqlalchemy.orm import Session

from app.core.config import settings

logger = logging.getLogger("market_data")

NON_EXCHANGE_QUOTED_TYPES = {
    "fixed deposits",
    "bonds",
    "ppf",
    "nps",
    "post office",
    "mutual funds",
    "mutual fund",
    "sips",
    "sip",
}


class MarketDataService:
    def __init__(self):
        self.api_key = os.getenv("ALPHA_VANTAGE_API_KEY", "")
        self.yahoo_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }

    def _resolve_yahoo_symbol(
        self,
        symbol: str,
        exchange: str | None = None,
        asset_type: str | None = None,
    ) -> str | None:
        clean_symbol = (symbol or "").strip().upper()
        if not clean_symbol:
            return None

        clean_exchange = (exchange or "").strip().upper()
        clean_type = (asset_type or "").strip().lower()

        # Skip non-stock holdings (e.g. Mutual Funds like "UTI") unless given an explicit Yahoo suffix
        has_suffix = any(ch in clean_symbol for ch in (".", "-", "="))
        if clean_type in NON_EXCHANGE_QUOTED_TYPES and not has_suffix:
            return None

        if not has_suffix:
            if clean_exchange == "NSE":
                return f"{clean_symbol}.NS"
            if clean_exchange == "BSE":
                return f"{clean_symbol}.BO"
            if clean_exchange == "CRYPTO":
                return f"{clean_symbol}-USD"

        return clean_symbol

    def fetch_price_for_symbol(
        self,
        symbol: str,
        exchange: str | None = None,
        asset_type: str | None = None,
    ) -> Dict[str, Any]:
        if not symbol:
            return {"success": False, "error": "No symbol provided"}

        yahoo_symbol = self._resolve_yahoo_symbol(symbol, exchange=exchange, asset_type=asset_type)
        if not yahoo_symbol:
            return {"success": False, "error": "Symbol skipped for non-exchange asset type"}

        clean_exchange = (exchange or "").strip().upper()

        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
            response = requests.get(url, headers=self.yahoo_headers, timeout=2.5)

            if response.status_code == 200:
                data = response.json()
                result = data.get("chart", {}).get("result", [])
                if result:
                    meta = result[0].get("meta", {})
                    currency = (meta.get("currency") or "").upper()
                    if clean_exchange in ("NSE", "BSE") and currency and currency != "INR":
                        return {"success": False, "error": f"Unexpected currency {currency} for {clean_exchange}"}

                    current_price = meta.get("regularMarketPrice")
                    previous_close = meta.get("previousClose", current_price)

                    if current_price is not None:
                        return {
                            "success": True,
                            "symbol": yahoo_symbol,
                            "price": float(current_price),
                            "previous_close": float(previous_close) if previous_close else float(current_price),
                            "source": "Yahoo Finance",
                        }
        except Exception as e:
            logger.warning(f"Yahoo Finance fetch failed for {yahoo_symbol}: {e}")

        return {"success": False, "error": "Failed to fetch live market price"}

    def update_prices_for_user(self, db: Session, user_id: int, force: bool = False) -> Tuple[bool, bool, str]:
        from app.models.investment import Investment

        investments = db.query(Investment).filter(Investment.user_id == user_id).all()
        if not investments:
            return False, True, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        now = datetime.now(timezone.utc)
        targets = []
        for inv in investments:
            if not inv.symbol:
                continue
            if not self._resolve_yahoo_symbol(inv.symbol, exchange=inv.exchange, asset_type=inv.asset_type):
                continue
            if force or not inv.price_last_updated:
                targets.append(inv)
                continue
            last_up = inv.price_last_updated
            if last_up.tzinfo is None:
                last_up = last_up.replace(tzinfo=timezone.utc)
            if (now - last_up).total_seconds() > 900:  # 15 minutes threshold
                targets.append(inv)

        if not targets:
            return False, True, now.strftime("%Y-%m-%d %H:%M:%S")

        fetch_jobs = [
            (inv.id, inv.symbol, inv.exchange, inv.asset_type)
            for inv in targets
        ]

        results: Dict[int, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(5, len(fetch_jobs))) as executor:
            futures = {
                inv_id: executor.submit(
                    self.fetch_price_for_symbol,
                    sym,
                    exch,
                    atype,
                )
                for inv_id, sym, exch, atype in fetch_jobs
            }
            for inv_id, future in futures.items():
                try:
                    results[inv_id] = future.result(timeout=3.5)
                except Exception as e:
                    logger.warning(f"Concurrent price fetch failed for holding {inv_id}: {e}")
                    results[inv_id] = {"success": False}

        live_api_working = False
        for inv in targets:
            res = results.get(inv.id, {})
            if res.get("success"):
                live_api_working = True
                inv.current_price = Decimal(str(res["price"]))
                inv.previous_close = Decimal(str(res["previous_close"]))
            # Always stamp attempted timestamp so failing tickers don't stall every page load
            inv.price_last_updated = now

        try:
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Error committing price updates: {e}")

        last_updated_str = now.strftime("%Y-%m-%d %H:%M:%S")
        return False, live_api_working, last_updated_str

market_data_service = MarketDataService()

def check_and_update_investments_from_transaction(db: Session, tx):
    """
    Checks if a transaction is an investment purchase and updates investment holdings accordingly.
    """
    from app.models.investment import Investment

    if tx.type != "expense":
        return

    desc = (tx.description or "").lower()

    is_investment = False
    if tx.category_id:
        from app.models.category_merchant import Category as DBCategory
        category = db.query(DBCategory).filter(DBCategory.id == tx.category_id).first()
        if category and category.name.lower() in ["investment", "investments", "portfolio", "mutual fund", "stock"]:
            is_investment = True

    if not is_investment:
        keywords = ["buy", "bought", "purchase", "invest", "mutual fund", "sip", "shares", "units"]
        if any(kw in desc for kw in keywords):
            is_investment = True

    if not is_investment:
        return

    user_investments = db.query(Investment).filter(Investment.user_id == tx.user_id).all()

    matched_inv = None
    for inv in user_investments:
        symbol_match = inv.symbol and inv.symbol.lower() in desc
        name_match = inv.asset_name and inv.asset_name.lower() in desc
        if symbol_match or name_match:
            matched_inv = inv
            break

    if not matched_inv:
        return

    qty = 0.0
    qty_match = re.search(r'(\d+(?:\.\d+)?)\s*(?:shares|units|qty|quantity|nos|co)', desc)
    if qty_match:
        qty = float(qty_match.group(1))
    else:
        numbers = [float(n) for n in re.findall(r'\b\d+(?:\.\d+)?\b', desc)]
        valid_qtys = [n for n in numbers if n != float(tx.amount) and n < 100000]
        if valid_qtys:
            qty = valid_qtys[0]

    if qty <= 0:
        price = float(matched_inv.current_price or matched_inv.purchase_price)
        if price > 0:
            qty = float(tx.amount) / price

    if qty <= 0:
        qty = 1.0

    tx_amt = Decimal(str(tx.amount))
    unit_price = tx_amt / Decimal(str(qty)) if qty > 0 else Decimal(str(matched_inv.purchase_price))

    from app.services.investment_service import add_buy_transaction
    add_buy_transaction(
        db=db,
        user_id=tx.user_id,
        investment=matched_inv,
        units=Decimal(str(qty)),
        price_per_unit=unit_price,
        transaction_date=tx.date,
        notes=f"Auto-logged from transaction: {tx.description or ''}"
    )


def update_all_market_prices():
    """Fetches and updates live prices for all distinct investments across users."""
    from app.core.database import SessionLocal
    from app.models.investment import Investment
    db = SessionLocal()
    try:
        user_ids = [uid[0] for uid in db.query(Investment.user_id).distinct().all() if uid[0] is not None]
        for uid in user_ids:
            try:
                market_data_service.update_prices_for_user(db, uid, force=False)
            except Exception as e:
                logger.exception(f"Error updating prices for user {uid}: {e}")
    except Exception as e:
        logger.exception(f"Failed to query investments for background price update: {e}")
    finally:
        db.close()


async def start_daily_price_updater():
    """Async background task that periodically updates investment prices."""
    interval_hours = getattr(settings, "PRICE_UPDATE_INTERVAL_HOURS", 24)
    interval_seconds = max(60, int(interval_hours * 3600))
    logger.info(f"Starting daily market price updater loop (interval: {interval_hours}h / {interval_seconds}s)")
    while True:
        try:
            await asyncio.to_thread(update_all_market_prices)
        except asyncio.CancelledError:
            logger.info("Daily market price updater loop received cancellation, shutting down")
            break
        except Exception as e:
            logger.exception(f"Error during market price update cycle: {e}")

        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            logger.info("Daily market price updater sleep cancelled, shutting down")
            break


