import logging

from app.config import settings
from app.core.logging import configure
from app.workers.mfg_worker import wait_for_shutdown

if __name__ == "__main__":
    configure(settings())
    logging.getLogger("mfg.connector").info("connector.unconfigured")
    wait_for_shutdown()
