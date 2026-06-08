import logging
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException

from .cloudflare_client import run_availability_watch, run_monitor, send_telegram
from .config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Expiry monitor: every 24 hours
    scheduler.add_job(run_monitor, "interval", hours=24, id="domain_monitor")
    # Availability watch: normal mode every 5 minutes, aggressive mode every 1 minute
    watch_interval = settings.watch_interval_seconds
    scheduler.add_job(run_availability_watch, "interval", seconds=watch_interval, id="availability_watch")
    scheduler.start()
    logger.info(
        "Scheduler started — expiry monitor every 24h, availability watch every %ds",
        watch_interval,
    )
    yield
    scheduler.shutdown(wait=False)
    logger.info("Scheduler stopped")


app = FastAPI(
    title="Cloudflare Domain Watchdog",
    description="Monitors registered domains for expiry and notifies when watchlist domains become available.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok"}


@app.post("/trigger-monitor", tags=["ops"])
def trigger_monitor():
    """Manually run the expiry monitor now."""
    try:
        triggered = run_monitor()
        return {"status": "completed", "domains_near_expiry": triggered}
    except Exception as exc:
        logger.exception("Manual monitor trigger failed")
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/trigger-availability-watch", tags=["ops"])
def trigger_availability_watch():
    """Manually run the availability watch now."""
    try:
        results = run_availability_watch()
        return {"status": "completed", "results": results}
    except Exception as exc:
        logger.exception("Manual availability watch failed")
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/test-alert/{domain}", tags=["ops"])
def test_alert(domain: str):
    """Fire a mock 'domain available' Telegram alert to verify the notification pipeline."""
    send_telegram(
        f"🟢 <b>DOMAIN AVAILABLE — ACT NOW!</b>\n\n"
        f"<code>{domain}</code> has just dropped and is available to register!\n\n"
        f"Register immediately:\n"
        f"dash.cloudflare.com/registrar\n\n"
        f"<i>(This was a test alert)</i>"
    )
    return {"status": "test alert sent", "domain": domain}


@app.post("/set-watch-interval/{seconds}", tags=["ops"])
def set_watch_interval(seconds: int):
    """Hot-swap the availability watch interval without restarting. Min 60s."""
    if seconds < 60:
        raise HTTPException(status_code=400, detail="Minimum interval is 60 seconds.")
    job = scheduler.get_job("availability_watch")
    scheduler.reschedule_job("availability_watch", trigger="interval", seconds=seconds)
    logger.info("Watch interval changed to %ds", seconds)
    return {"status": "updated", "interval_seconds": seconds}
