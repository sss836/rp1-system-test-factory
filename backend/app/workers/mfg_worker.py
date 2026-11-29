import signal
from threading import Event


def wait_for_shutdown():
    stopped = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    stopped.wait()


if __name__ == "__main__":
    wait_for_shutdown()
