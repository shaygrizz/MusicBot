"""Small rolling diagnostics for admin only. No raw exceptions, links or Telegram IDs."""

import math
import os
import re
import time
from collections import Counter, defaultdict, deque
from threading import Lock

_LIMIT = 500
_samples = defaultdict(lambda: deque(maxlen=_LIMIT))
_failed = deque(maxlen=20)
_pause = {}
_lock = Lock()
SHOW_MISSES = os.getenv("ADMIN_SEARCH_MISSES", "0") == "1"


def reason(error):
    if isinstance(error, TimeoutError):
        return "Timeout"
    message = str(error).lower()
    if "not a bot" in message or "блокировк" in message or "youtube временно пропущен" in message:
        return "YouTube unavailable"
    if code := re.search(r"\b(403|429|451|502|503|504)\b", message):
        return f"HTTP {code[1]}"
    if "50 mb" in message:
        return "File too large"
    return "Unavailable"


def record(name, start, status="ok", query=""):
    elapsed = round(1000 * (time.monotonic() - start))
    with _lock:
        rows = _samples[name]
        rows.append((max(0, elapsed), status))
        if name.startswith(("Source · ", "Backup · ")):
            if status == "ok":
                _pause.pop(name, None)
            elif status in {"HTTP 403", "HTTP 451", "HTTP 429", "HTTP 503", "Timeout"}:
                if status == "HTTP 429" or (len(rows) >= 2 and rows[-2][1] == status):
                    _pause[name] = time.monotonic() + 60
        if status != "ok" and query and SHOW_MISSES and not re.search(r"[:/@]|\d{6,}", query):
            _failed.appendleft((" ".join(query.split())[:100], status))


def cooldown(name):
    with _lock:
        return max(0, math.ceil(_pause.get(name, 0) - time.monotonic()))


def summary():
    with _lock:
        groups = {k: list(v) for k, v in _samples.items()}
        misses = list(_failed)
    data = {}
    for key, rows in groups.items():
        times = sorted(t for t, _ in rows)
        n = len(rows)
        if not n:
            continue
        failures = Counter(s for _, s in rows if s != "ok")
        data[key] = {
            "count": n,
            "ok": n - sum(failures.values()),
            "avg": round(sum(times) / n),
            "p50": times[(n - 1) // 2],
            "p95": times[math.ceil(0.95 * n) - 1],
            "errors": dict(failures),
            "pause": cooldown(key),
        }
    return {"series": data, "misses": misses, "limit": _LIMIT, "show_misses": SHOW_MISSES}
