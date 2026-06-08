import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

from .config import settings

logger = logging.getLogger(__name__)

CF_BASE = "https://api.cloudflare.com/client/v4"
EXPIRY_THRESHOLD_DAYS = 45
# Standard .com: 30d grace + 30d redemption + 5d pending delete = 65 days total
COM_DROP_DAYS = 65


def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.cloudflare_api_token}",
        "Content-Type": "application/json",
    }


def _get(path: str, params: Optional[Dict] = None) -> Any:
    url = f"{CF_BASE}{path}"
    resp = requests.get(url, headers=_headers(), params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def send_telegram(message: str) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": settings.telegram_chat_id,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        logger.info("Telegram notification sent")
    except requests.RequestException as exc:
        logger.error("Telegram notification failed: %s", exc)


# ---------------------------------------------------------------------------
# Monitor — registered domains nearing expiry
# ---------------------------------------------------------------------------

def fetch_registered_domains() -> List[Dict]:
    data = _get(f"/accounts/{settings.cloudflare_account_id}/registrar/domains")
    return data.get("result", [])


def _days_until_expiry(domain: Dict) -> Optional[int]:
    expires_at = domain.get("expires_at")
    if not expires_at:
        return None
    expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    return (expiry - datetime.now(tz=timezone.utc)).days


def _build_monitor_message(domain: Dict, days_left: int) -> str:
    name = domain.get("name", "unknown")
    expiry_date = domain.get("expires_at", "")[:10]

    if days_left >= 0:
        # Not yet expired — standard renewal warning
        return (
            f"⚠️ <b>Domain Expiring Soon</b>\n\n"
            f"Domain: <code>{name}</code>\n"
            f"Expires in: <b>{days_left} days</b> ({expiry_date})\n\n"
            f"Renew now to avoid losing it → dash.cloudflare.com"
        )

    # Already expired — calculate estimated drop date
    days_since_expiry = abs(days_left)
    days_until_drop = COM_DROP_DAYS - days_since_expiry

    if days_until_drop > 0:
        return (
            f"⏳ <b>Domain in Redemption Period</b>\n\n"
            f"Domain: <code>{name}</code>\n"
            f"Expired: {expiry_date} ({days_since_expiry} days ago)\n"
            f"Exits redemption in: <b>~{days_until_drop} days</b>\n\n"
            f"Do NOT pay the redemption fee.\n"
            f"Watch for the drop — it will be available at normal price (~$10)."
        )
    else:
        # Past the estimated drop date — could drop any moment
        return (
            f"🔴 <b>Domain Drop Imminent!</b>\n\n"
            f"Domain: <code>{name}</code>\n"
            f"Expired: {expiry_date} ({days_since_expiry} days ago)\n"
            f"Status: <b>Pending delete / dropping any moment</b>\n\n"
            f"Watchdog is polling every 30s. You will be alerted the instant it's available."
        )


def run_monitor() -> List[Dict]:
    """Check all registered domains; send smart drop-timeline alerts via Telegram."""
    domains = fetch_registered_domains()
    triggered = []
    for domain in domains:
        days_left = _days_until_expiry(domain)
        if days_left is None:
            continue
        if days_left <= EXPIRY_THRESHOLD_DAYS:
            logger.warning("Domain %s: %d days left", domain.get("name"), days_left)
            send_telegram(_build_monitor_message(domain, days_left))
            triggered.append({"domain": domain.get("name"), "days_left": days_left})
    logger.info("Monitor complete. %d/%d domains near expiry.", len(triggered), len(domains))
    return triggered


# ---------------------------------------------------------------------------
# Availability watch — notify when watchlist domains become available
# ---------------------------------------------------------------------------

def check_domain_availability(domain_name: str) -> bool:
    """Return True if domain is available (not registered anywhere).

    Uses RDAP — the authoritative public registry protocol.
    404 = domain does not exist in the registry = available to register.
    """
    tld = domain_name.rsplit(".", 1)[-1].lower()
    rdap_roots = {
        "com": "https://rdap.verisign.com/com/v1",
        "net": "https://rdap.verisign.com/net/v1",
        "org": "https://rdap.publicinterestregistry.org/rdap",
    }
    base = rdap_roots.get(tld, f"https://rdap.org")
    url = f"{base}/domain/{domain_name}"
    try:
        resp = requests.get(url, timeout=10)
        if resp.status_code == 404:
            return True   # not found in registry = available
        return False      # registered
    except requests.RequestException as exc:
        logger.error("RDAP check failed for %s: %s", domain_name, exc)
        return False


def run_availability_watch() -> List[Dict]:
    """Check each watchlist domain; send Telegram alert if it becomes available."""
    # Build a set of domains currently in the user's Cloudflare account
    try:
        your_domains = {d.get("name", "").lower() for d in fetch_registered_domains()}
    except Exception:
        your_domains = set()

    results = []
    for domain_name in settings.watchlist:
        available = check_domain_availability(domain_name)
        if available:
            logger.info("AVAILABLE: %s is now registrable — notifying", domain_name)
            send_telegram(
                f"🟢 <b>DOMAIN AVAILABLE — ACT NOW!</b>\n\n"
                f"<code>{domain_name}</code> has just dropped and is available to register!\n\n"
                f"Register immediately:\n"
                f"dash.cloudflare.com/registrar"
            )
            results.append({"domain": domain_name, "status": "available"})
        else:
            if domain_name.lower() in your_domains:
                status = "in_redemption"
                logger.debug("WATCH: %s is yours — still in redemption", domain_name)
            else:
                status = "owned_by_someone_else"
                logger.debug("WATCH: %s is registered by a third party", domain_name)
            results.append({"domain": domain_name, "status": status})
    return results


# ---------------------------------------------------------------------------
# Daily morning summary
# ---------------------------------------------------------------------------

def run_daily_summary() -> None:
    """Send a full morning digest of all registered + watchlist domains to Telegram."""
    from datetime import date
    today = date.today().strftime("%B %d, %Y")

    # --- Registered domains section ---
    try:
        domains = fetch_registered_domains()
    except Exception as exc:
        logger.error("Daily summary: failed to fetch domains: %s", exc)
        domains = []

    registered_lines = []
    for domain in domains:
        name = domain.get("name", "unknown")
        days_left = _days_until_expiry(domain)
        if days_left is None:
            registered_lines.append(f"• <code>{name}</code> — expiry unknown")
        elif days_left >= 0:
            registered_lines.append(f"• <code>{name}</code> — expires in {days_left}d")
        else:
            days_since = abs(days_left)
            days_until_drop = COM_DROP_DAYS - days_since
            if days_until_drop > 0:
                registered_lines.append(
                    f"• <code>{name}</code> — ⏳ in redemption, drops in ~{days_until_drop}d"
                )
            else:
                registered_lines.append(
                    f"• <code>{name}</code> — 🔴 DROP IMMINENT"
                )

    # --- Watchlist section ---
    try:
        your_domains = {d.get("name", "").lower() for d in domains}
    except Exception:
        your_domains = set()

    watchlist_lines = []
    for domain_name in settings.watchlist:
        available = check_domain_availability(domain_name)
        if available:
            watchlist_lines.append(f"• <code>{domain_name}</code> — 🟢 AVAILABLE NOW!")
        elif domain_name.lower() in your_domains:
            days_left = next(
                (_days_until_expiry(d) for d in domains if d.get("name", "").lower() == domain_name.lower()),
                None,
            )
            days_until_drop = COM_DROP_DAYS - abs(days_left) if days_left is not None and days_left < 0 else None
            drop_str = f"~{days_until_drop}d" if days_until_drop and days_until_drop > 0 else "imminent"
            watchlist_lines.append(f"• <code>{domain_name}</code> — ⏳ redemption, drops in {drop_str}")
        else:
            watchlist_lines.append(f"• <code>{domain_name}</code> — 🔒 owned by someone else")

    registered_block = "\n".join(registered_lines) if registered_lines else "No registered domains found."
    watchlist_block = "\n".join(watchlist_lines) if watchlist_lines else "Watchlist is empty."

    message = (
        f"☀️ <b>Daily Domain Report — {today}</b>\n"
        f"━━━━━━━━━━━━━━━━\n\n"
        f"<b>Your Registered Domains:</b>\n{registered_block}\n\n"
        f"<b>Watchlist:</b>\n{watchlist_block}\n\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"<i>Next report tomorrow morning.</i>"
    )
    send_telegram(message)
    logger.info("Daily summary sent.")
