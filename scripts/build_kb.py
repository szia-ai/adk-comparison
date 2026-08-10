"""Provision the objection KB backends.

- ``local``:  regenerate the committed shared embedding cache
  (data/objection_embeddings.json) — run after any objections.md edit.
- ``hosted``: create/refresh the OpenAI hosted vector store for the
  openai-agents FileSearchTool and print the RILEY_VS_ID to put in .env.

Both need OPENAI_API_KEY. Usage: python scripts/build_kb.py {local|hosted}
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def build_local() -> None:
    from data.kb import write_entry_embeddings

    path = write_entry_embeddings()
    print(f"Wrote {path} — commit it (deterministic doc vectors for all machines).")


def build_hosted() -> None:
    from openai import OpenAI

    from data.store import OBJECTIONS_MD

    client = OpenAI()
    store = client.vector_stores.create(name="riley-objections")
    with OBJECTIONS_MD.open("rb") as handle:
        client.vector_stores.files.upload_and_poll(vector_store_id=store.id, file=handle)
    print(f"Hosted vector store ready. Put this in .env:\nRILEY_VS_ID={store.id}")


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["local", "hosted"])
    args = parser.parse_args()
    build_local() if args.target == "local" else build_hosted()


if __name__ == "__main__":
    main()
