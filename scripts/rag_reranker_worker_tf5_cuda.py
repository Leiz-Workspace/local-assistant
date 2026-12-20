"""Run the ADR-224 reranker worker with CUDA torch and transformers 5.20.0 under a GPU lease (ADR-224 §9.3).

The same protocol and checks as scripts/rag_reranker_worker.py; the host starts it only with
RAG_RERANK_DEVICE=cuda, one CUDA_VISIBLE_DEVICES index and a held short GPU lease."""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["torch==2.10.0+cu128", "transformers==5.20.0", "numpy==2.5.4", "httpx==0.28.1", "typing-extensions==4.15.0"]
# [tool.uv.sources]
# torch = { index = "pytorch-cu128" }
# [[tool.uv.index]]
# name = "pytorch-cu128"
# url = "https://download.pytorch.org/whl/cu128"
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
