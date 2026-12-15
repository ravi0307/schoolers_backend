"""Background sender for durable billing invoice email notifications."""
import logging
import time

from common.database import SessionLocal
from common.email import deliver_one_billing_email

logger = logging.getLogger(__name__)

POLL_SECONDS = 5
BATCH_SIZE = 20


def drain_billing_email_queue(batch_size: int = BATCH_SIZE) -> int:
    """Deliver up to ``batch_size`` currently eligible invoice emails."""
    processed = 0
    for _ in range(batch_size):
        db = SessionLocal()
        try:
            if not deliver_one_billing_email(db):
                break
            processed += 1
        except Exception:
            db.rollback()
            logger.exception("Invoice email worker could not process the outbox")
            break
        finally:
            db.close()
    return processed


def run() -> None:
    """Poll continuously; pending outbox rows survive service restarts."""
    logger.info("Billing invoice email worker started")
    while True:
        processed = drain_billing_email_queue()
        if processed == 0:
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
