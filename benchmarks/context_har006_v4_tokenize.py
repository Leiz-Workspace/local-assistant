"""Offline tokenizer helpers for HAR-006 v4 planning and band checks."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path


def tokenizer_files(assets):
    root = Path(assets) / "runtimes/llama.cpp/build-cuda/bin"
    binary = root / "llama-tokenize"
    if not binary.exists():
        raise FileNotFoundError(binary)
    files = [binary]
    for path in sorted(root.glob("*.so*")):
        files.append(path)
    models = Path(assets) / "models"
    for path in sorted(models.glob("*.gguf")):
        files.append(path)
    return {
        str(path.relative_to(assets)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
    }


def offline_prompt_tokens(prompt, *, binary):
    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = ""
    result = subprocess.run(
        [str(binary), "--stdin", "--ids", "--no-bos", "--no-escape", "--log-disable"],
        input=prompt.encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        env=env,
    )
    return [int(value) for value in result.stdout.split()]


def check_at(prompt, *, binary, limit):
    return len(offline_prompt_tokens(prompt, binary=binary)) <= limit
