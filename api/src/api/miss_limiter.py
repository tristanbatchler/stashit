import ipaddress
import time
from collections import OrderedDict, deque
from collections.abc import Callable


class MissLimiter:
    """Counts lookups of stashes that don't exist, per visitor, to stop people guessing links.

    Counts are kept in memory, so they reset on restart and assume a single API process.
    """

    def __init__(
        self,
        max_misses: int,
        window_seconds: float,
        max_visitors: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_misses: int = max_misses
        self._window_seconds: float = window_seconds
        self._max_visitors: int = max_visitors
        self._clock: Callable[[], float] = clock
        self._misses: OrderedDict[str, deque[float]] = OrderedDict()

    @staticmethod
    def _key(ip_addr: str) -> str:
        # One IPv6 customer usually controls a whole /64, so count it as one visitor.
        ip = ipaddress.ip_address(ip_addr)
        if ip.version == 6:
            return str(ipaddress.ip_network((ip, 64), strict=False))
        return str(ip)

    def is_blocked(self, ip_addr: str) -> bool:
        key = self._key(ip_addr)
        misses = self._misses.get(key)
        if misses is None:
            return False

        oldest_allowed = self._clock() - self._window_seconds
        while misses and misses[0] <= oldest_allowed:
            _ = misses.popleft()
        if not misses:
            del self._misses[key]
            return False

        return len(misses) >= self._max_misses

    def record_miss(self, ip_addr: str) -> None:
        key = self._key(ip_addr)
        self._misses.setdefault(key, deque(maxlen=self._max_misses)).append(
            self._clock()
        )
        self._misses.move_to_end(key)
        if len(self._misses) > self._max_visitors:
            _ = self._misses.popitem(last=False)
