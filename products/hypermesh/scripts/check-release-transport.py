"""Check the production Azure async transport without contacting Azure.

Run after a no-dev dependency sync. Importing azure.identity.aio alone does
not exercise the optional HTTP transport selected when clients are constructed.
"""
import asyncio

from azure.core.pipeline.transport import AioHttpTransport
from hypermesh_service.updates.azure_blob import AzureUserDelegationStore


async def check() -> None:
    store = AzureUserDelegationStore(
        account="transportcheck", container="releases", client_id=None
    )
    try:
        # Opens a local HTTP session only; no request or token acquisition.
        async with AioHttpTransport():
            await store._service_client()
    finally:
        await store.aclose()


if __name__ == "__main__":
    asyncio.run(check())
    print("Blob SDK transport initialized successfully (no Azure requests).")
