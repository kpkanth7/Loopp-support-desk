"""Create storage and index the corpus. Live indexing requires an explicit switch."""

import argparse
import asyncio

from .provider import Provider
from .retrieval import index
from .store import Store

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live",
        action="store_true",
        help="Meter and request OpenAI document embeddings",
    )
    args = parser.parse_args()
    store = Store()
    store.initialize()
    asyncio.run(index(store, Provider(store), args.live))
    print("Indexed the policy catalog.")
