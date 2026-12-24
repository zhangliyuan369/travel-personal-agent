"""Single-process controls for paid synthetic evaluations, separate from live traffic."""

import json
import os
import random
import re
import sys
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

# Local evaluation defaults, not claims about the account's actual limits.
MODEL_GAP = 3.1
BACKOFF = (10, 60)
MAX_WAIT = 120


def limit_kind(response):
    # Only allowlisted labels can reach a log. Never log a response body or headers.
    labels = set(re.findall(r"\b(?:RPM|TPM|RPH|RPD|TPD)\b", response.text[:4096].upper()))
    return next((x for x in ("RPD", "TPD", "RPH", "RPM", "TPM") if x in labels), "unknown")


def retry_after(value):
    """Return seconds for a delay or HTTP date. Never truncate a long server wait."""
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return int(value) if len(value) < 10 else MAX_WAIT + 1
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def retry_delay(response, retries):
    if retries >= len(BACKOFF) or limit_kind(response) in {"RPD", "TPD", "RPH"}:
        return None
    delay = retry_after(response.headers.get("Retry-After"))
    if delay is not None:
        return None if delay > MAX_WAIT else max(1, delay)
    return BACKOFF[retries] + random.uniform(0, 1)


def write_atomic(path, data):
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as fp:
        tmp = Path(fp.name)
        try:
            json.dump(data, fp, ensure_ascii=False, allow_nan=False)
            fp.flush()
            os.fsync(fp.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class Trial:
    """Reserve before sending. Never refund an uncertain request after an interruption."""

    def __init__(self, path, *, resume, signature, ceiling):
        self.path = path
        self.ceiling = ceiling
        self.ready = {}
        self.state = {"signature": signature, "reserved": 0, "profiles": {}, "finished": False}
        if resume:
            if path is None or not path.is_file():
                raise SystemExit("No compatible checkpoint found.")
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise SystemExit("Unreadable checkpoint.") from None
            if (
                not isinstance(saved, dict)
                or saved.get("signature") != signature
                or type(saved.get("reserved")) is not int
                or not 0 <= saved["reserved"] <= ceiling
                or not isinstance(saved.get("profiles"), dict)
                or saved.get("finished") is not False
            ):
                raise SystemExit("Incompatible or completed checkpoint.")
            self.state = saved
        elif path is not None:
            with path.open("x", encoding="utf-8") as fp:
                json.dump(self.state, fp)

    def save(self):
        if self.path:
            write_atomic(self.path, self.state)

    def reserve(self, model):
        if self.state["reserved"] >= self.ceiling:
            raise RuntimeError("retrieval request budget exhausted")
        self.state["reserved"] += 1
        self.save()
        wait = self.ready.get(model, 0) - time.monotonic()
        pause(wait)
        self.ready[model] = time.monotonic() + MODEL_GAP

    def record(self, cloud, rows):
        self.state["profiles"][cloud.mode] = {
            "rows": rows,
            "requests": dict(cloud.calls),
            "tokens": dict(cloud.tokens),
            "unmetered": dict(cloud.unmetered),
            "timings": {k: v.copy() for k, v in cloud.timings.items()},
            "limited": dict(cloud.limited),
            "wait_s": cloud.wait_s,
        }
        self.save()

    def restore(self, cloud, cases):
        previous = self.state["profiles"].get(cloud.mode)
        if previous is None:
            return []
        rows = previous["rows"]
        if len(rows) > len(cases) or any(
            row["id"] != case.name or row["gold"] != sorted(case.gold)
            for row, case in zip(rows, cases)
        ):
            raise SystemExit("Checkpoint case mismatch.")
        for counter, key in (
            (cloud.calls, "requests"),
            (cloud.tokens, "tokens"),
            (cloud.unmetered, "unmetered"),
            (cloud.limited, "limited"),
        ):
            counter.update(previous[key])
        cloud.timings = {k: v.copy() for k, v in previous["timings"].items()}
        cloud.wait_s = previous["wait_s"]
        print(f"{cloud.mode} 恢复已完成的 {len(rows)}/{len(cases)} 题", flush=True)
        return rows


def pause(seconds):
    if seconds <= 0:
        return 0.0
    start = time.monotonic()
    time.sleep(seconds)
    return time.monotonic() - start


def log_limit(model, endpoint, kind, delay):
    action = f"等待 {delay:.1f} 秒后重试" if delay is not None else "暂停该模型"
    print(f"{model} {endpoint} HTTP 429 ({kind})，{action}", file=sys.stderr, flush=True)
