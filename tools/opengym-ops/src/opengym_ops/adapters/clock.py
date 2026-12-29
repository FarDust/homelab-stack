import time


class SystemClock:
    def unix(self) -> int:
        return int(time.time())

    def elapsed(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
