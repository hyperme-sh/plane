"""Request a bounded sweep through the running TEST Plane's capacity pool."""
from http.client import HTTPConnection
import os


def request():
    connection = HTTPConnection("127.0.0.1", 8000, timeout=40)
    try:
        connection.request("POST", "/api/v1/hypermesh/internal/test/qualify-gateway",
                           headers={"X-Internal-Token": os.environ["HYPERMESH_INTERNAL_TOKEN"]})
        return connection.getresponse().status == 202
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        accepted = request()
    except Exception:
        raise SystemExit("TEST delegation request unavailable") from None
    if not accepted:
        raise SystemExit("TEST delegation request rejected")
    print("TEST delegation sweep complete")
