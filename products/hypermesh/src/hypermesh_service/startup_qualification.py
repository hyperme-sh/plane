"""Request a bounded sweep through the running TEST Plane's capacity pool."""
from datetime import UTC, datetime
from http.client import HTTPConnection
import os
import time


def request(timeout):
    connection = HTTPConnection("127.0.0.1", 8000, timeout=timeout)
    try:
        connection.request("POST", "/api/v1/hypermesh/internal/test/qualify-gateway",
                           headers={"X-Internal-Token": os.environ["HYPERMESH_INTERNAL_TOKEN"]})
        return connection.getresponse().status
    finally:
        connection.close()


def utc_now():
    return datetime.now(UTC)


def sweep():
    # Infra reads only the process exit status. Never emit headers or response bodies.
    start = utc_now()
    deadline = time.monotonic() + 40
    for delay in (0, 1, 3):
        if delay:
            time.sleep(delay)
        now = utc_now()
        if now.minute >= 50 or now.replace(minute=0, second=0, microsecond=0) != start.replace(
                minute=0, second=0, microsecond=0):
            return 20
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 21
        try:
            status = request(remaining)
        except TimeoutError:
            return 21
        except Exception:
            return 22
        if status == 202:
            return 0
        if status in (401, 403):
            return 23
        if status == 404:
            return 24
        if status not in (409, 503):
            return 25
    return 26 if status == 409 else 27


if __name__ == "__main__":
    result = sweep()
    if result == 0:
        print("TEST delegation sweep complete")
    raise SystemExit(result)
