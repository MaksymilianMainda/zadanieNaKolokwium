import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

lane = ContextVar("lane", default=0)
events: list[dict] = []


@contextmanager
def span(name: str, **args):
    start = time.perf_counter()
    try:
        yield
    finally:
        events.append({
            "name": name,
            "ph": "X",
            "pid": 1,
            "tid": lane.get(),
            "ts": start * 1e6,
            "dur": (time.perf_counter() - start) * 1e6,
            "args": args,
        })


def save(path: str):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"traceEvents": events}, f)

    stats: dict[str, list[float]] = {}
    for event in events:
        stats.setdefault(event["name"], []).append(event["dur"] / 1e6)

    logger.info(f"{'step':<14}{'count':>6}{'total s':>10}{'avg s':>8}{'max s':>8}")
    for name, times in sorted(stats.items(), key=lambda item: -sum(item[1])):
        logger.info(f"{name:<14}{len(times):>6}{sum(times):>10.1f}{sum(times) / len(times):>8.2f}{max(times):>8.2f}")
    logger.info(f"Flame chart saved to {path}")
    events.clear()