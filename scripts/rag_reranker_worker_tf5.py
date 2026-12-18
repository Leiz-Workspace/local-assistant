"""Run the ADR-224 reranker worker on CPU torch with transformers 5.20.0 (Nemotron-3.5-Rerank, ADR-224 §9.2).

The same protocol and checks as scripts/rag_reranker_worker.py. Ministral3 needs transformers
5.x, so this kind gets its own isolated environment (version pinned by the model card)."""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["torch==2.10.0+cpu", "transformers==5.20.0", "numpy==2.5.4", "httpx==0.28.1", "typing-extensions==4.15.0"]
# [tool.uv.sources]
# torch = { index = "pytorch-cpu" }
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
# ///

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.rag_reranker_worker import main  # noqa: E402

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
