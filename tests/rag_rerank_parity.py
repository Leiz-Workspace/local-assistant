"""Tiny-model parity of the rebuilt reranker/embedder models against their references (ADR-224 §9).

Run inside a worker uv environment (``tests/test_rag_rerank_parity.py`` does it):

    <env>/bin/python -I tests/rag_rerank_parity.py tf4|tf5 [MODELS_ROOT]

Every model is a tiny random float32 configuration (a few thousand parameters), so nothing
large is loaded. References:

- llama-nemotron: the reviewed ``llama_bidirectional_model.py`` (sha256-checked, imported
  from a private copy here only; the worker never imports it), left padding as in its card;
- Qwen3-VL-Reranker: ``Qwen3VLForConditionalGeneration`` logits, LogitScore
  ``logit[yes] - logit[no]`` of the last position, full-model rope index, left padding;
- Nemotron-3.5-Rerank: the reviewed ``model.py`` (sha256-checked) on a padded batch;
- Nemotron-3-Embed: the card's transformers example (``AutoModel`` + average pool + L2).

Hand-computed references: mean pooling, the linear head, the sigmoid and the MRL slice are
recomputed with plain Python floats from the hidden states. Properties: a pair scores the
same alone and inside a padded batch, and attention is bidirectional (a later token changes
the first position's state). One JSON object is printed; exit 0 even when a check fails, the
pytest wrapper asserts the fields.
"""

import hashlib
import importlib.util
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import torch  # noqa: E402

from scripts import rag_reranker_runtime as rt  # noqa: E402

REVIEWED = {
    "llama_bidirectional_model.py": (
        "candidates/rag/llama-nemotron-rerank-1b-v2",
        "f0911d5b1ff55fed248a0f10a9a5dea5af3e61425b0d00617404688a3b4b3196",
    ),
    "model.py": (
        "candidates/rag/nemotron-3.5-rerank-1b-bf16",
        "2eacda8f8c3a7420dbbee4c81ad4d5541b3e0ec357036cd9062071e938a3a376",
    ),
}
TOL = 2e-5


def reviewed_module(models, name, alias):
    """Import a reviewed remote file from a private copy after checking its sha256."""
    folder, digest = REVIEWED[name]
    source = Path(models) / folder / name
    if not source.is_file():
        return None
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise SystemExit(f"reviewed file changed: {name}")
    copy = Path(tempfile.mkdtemp()) / f"{alias}.py"
    copy.write_bytes(data)
    spec = importlib.util.spec_from_file_location(alias, copy)
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    shutil.rmtree(copy.parent)
    return module


def batch(rows, pad, side):
    width = max(map(len, rows))
    ids, mask = [], []
    for row in rows:
        fill = [pad] * (width - len(row))
        ids.append(fill + row if side == "left" else row + fill)
        ones = [1] * len(row)
        zeros = [0] * (width - len(row))
        mask.append(zeros + ones if side == "left" else ones + zeros)
    return torch.tensor(ids), torch.tensor(mask)


ROWS = [[5, 9, 3, 7, 11, 4], [6, 2, 8], [10, 12, 13, 14]]


def diff(a, b):
    return max(abs(x - y) for x, y in zip(a, b, strict=True))


def hand_mean_pool_head(hidden, mask, weight, scale=1.0):
    """Plain-float mean pool of real tokens, dot with the head, divided by ``scale``."""
    out = []
    for rows, flags in zip(hidden, mask):
        kept = [row for row, flag in zip(rows, flags) if flag]
        pooled = [sum(col) / len(kept) for col in zip(*kept)]
        out.append(sum(p * w for p, w in zip(pooled, weight)) / scale)
    return out


def llama_nemotron(models):
    reference = reviewed_module(
        models, "llama_bidirectional_model.py", "reviewed_llama_bidirectional"
    )
    if reference is None:
        return {"skipped": "reviewed file not present"}
    from transformers import LlamaConfig
    from transformers.models.llama.modeling_llama import LlamaModel

    torch.manual_seed(0)
    config = reference.LlamaBidirectionalConfig(
        vocab_size=32,
        hidden_size=16,
        intermediate_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        head_dim=4,
        pooling="avg",
        temperature=1.0,
        pad_token_id=0,
        rope_scaling={
            "factor": 32.0,
            "high_freq_factor": 4.0,
            "low_freq_factor": 1.0,
            "original_max_position_embeddings": 8192,
            "rope_type": "llama3",
        },
        num_labels=1,
    )
    config._attn_implementation = "sdpa"
    ref = reference.LlamaBidirectionalForSequenceClassification(config).eval()
    ours_config = LlamaConfig(**config.to_dict())
    ours_config._attn_implementation = "sdpa"
    ours = rt.nemotron_llama_module(ours_config, LlamaModel, torch).eval()
    ours.load_state_dict(ref.state_dict())
    scorer = rt.NemotronLlamaReranker.__new__(rt.NemotronLlamaReranker)
    scorer.torch, scorer.device, scorer.model = torch, "cpu", ours
    scorer.temperature = 1.0
    with torch.inference_mode():
        ids, mask = batch(ROWS, 0, "left")
        expected = ref(input_ids=ids, attention_mask=mask).logits[:, 0].tolist()
        right_ids, right_mask = batch(ROWS, 0, "right")
        got = scorer.single_logits(right_ids.tolist(), right_mask.tolist())
        alone = [scorer.single_logits([row], [[1] * len(row)])[0] for row in ROWS]
        hidden = rt.bidirectional_hidden(ours.model, right_ids, right_mask, torch)
        hand = hand_mean_pool_head(
            hidden.tolist(), right_mask.tolist(), ours.score.weight[0].tolist()
        )
        changed = list(ROWS[0])
        changed[-1] = 1
        first = rt.bidirectional_hidden(
            ours.model, torch.tensor([ROWS[0], changed]), torch.ones(2, 6), torch
        )[:, 0]
    return {
        "reference_vs_ours": diff(expected, got),
        "alone_vs_batch": diff(alone, got),
        "hand_vs_ours": diff(hand, got),
        "bidirectional": bool((first[0] - first[1]).abs().max() > 1e-6),
        "sigmoid": diff(
            scorer_scores(scorer, right_ids, right_mask),
            [1 / (1 + math.exp(-x)) for x in got],
        ),
    }


def scorer_scores(scorer, ids, mask):
    return scorer.row_scores(ids.tolist(), mask.tolist())


def qwen_vl(models):
    from transformers import Qwen3VLConfig, Qwen3VLForConditionalGeneration
    from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextModel

    torch.manual_seed(1)
    config = Qwen3VLConfig(
        text_config=dict(
            vocab_size=40,
            hidden_size=16,
            intermediate_size=32,
            num_hidden_layers=2,
            num_attention_heads=4,
            num_key_value_heads=2,
            head_dim=8,
            rope_scaling={
                "rope_type": "default",
                "mrope_section": [2, 1, 1],
                "mrope_interleaved": True,
            },
            tie_word_embeddings=True,
            pad_token_id=0,
        ),
        vision_config=dict(
            depth=1,
            hidden_size=16,
            intermediate_size=32,
            num_heads=2,
            out_hidden_size=16,
            deepstack_visual_indexes=[0],
        ),
        tie_word_embeddings=True,
        image_token_id=37,
        video_token_id=38,
        vision_start_token_id=36,
    )
    config._attn_implementation = "sdpa"
    config.text_config._attn_implementation = "sdpa"
    ref = Qwen3VLForConditionalGeneration(config).eval()
    no_id, yes_id = 21, 22
    ours = Qwen3VLTextModel(config.text_config).eval()
    state = {
        key[len("model.language_model.") :]: value
        for key, value in ref.state_dict().items()
        if key.startswith("model.language_model.")
    }
    ours.load_state_dict(state)
    scorer = rt.Qwen3VLYesNoReranker.__new__(rt.Qwen3VLYesNoReranker)
    scorer.torch, scorer.device, scorer.model = torch, "cpu", ours
    scorer.no_id, scorer.yes_id = no_id, yes_id
    with torch.inference_mode():
        ids, mask = batch(ROWS, 0, "left")
        logits = ref(input_ids=ids, attention_mask=mask).logits[:, -1]
        expected = (logits[:, yes_id] - logits[:, no_id]).tolist()
        rows = scorer.class_logits(ids.tolist(), mask.tolist())
        got = [yes - no for no, yes in rows]
        alone = []
        for row in ROWS:
            no, yes = scorer.class_logits([row], [[1] * len(row)])[0]
            alone.append(yes - no)
        scores = scorer.row_scores(ids.tolist(), mask.tolist())
    return {
        "reference_vs_ours": diff(expected, got),
        "alone_vs_batch": diff(alone, got),
        "sigmoid": diff(scores, [1 / (1 + math.exp(-x)) for x in expected]),
    }


def nemotron_mistral3(models):
    reference = reviewed_module(models, "model.py", "reviewed_nemotron_mistral3")
    if reference is None:
        return {"skipped": "reviewed file not present"}
    from transformers import Mistral3Config
    from transformers.models.ministral3.modeling_ministral3 import Ministral3Model

    torch.manual_seed(2)
    text = dict(
        model_type="ministral3",
        vocab_size=48,
        hidden_size=16,
        intermediate_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        head_dim=4,
        is_causal=False,
        pad_token_id=11,
        sliding_window=None,
        rope_parameters={
            "rope_type": "yarn",
            "rope_theta": 1000000.0,
            "factor": 16.0,
            "original_max_position_embeddings": 16384,
            "beta_fast": 32.0,
            "beta_slow": 1.0,
            "mscale": 1.0,
            "mscale_all_dim": 1.0,
            "llama_4_scaling_beta": 0.1,
        },
    )
    vision = dict(
        model_type="pixtral",
        hidden_size=16,
        intermediate_size=32,
        num_hidden_layers=1,
        num_attention_heads=2,
        head_dim=8,
        image_size=28,
        patch_size=14,
    )
    config = Mistral3Config(
        text_config=text, vision_config=vision, image_token_index=10
    )
    config._attn_implementation = "sdpa"
    config.text_config._attn_implementation = "sdpa"
    ref = reference.Mistral3ForSequenceClassification(config).eval()
    ours = torch.nn.Module()
    ours.model = Ministral3Model(config.text_config).eval()
    for layer in ours.model.layers:
        layer.self_attn.is_causal = False
    ours.model.load_state_dict(
        {
            key[len("model.language_model.") :]: value
            for key, value in ref.state_dict().items()
            if key.startswith("model.language_model.")
        }
    )
    ours.score = torch.nn.Linear(16, 1, bias=False).float()
    ours.score.weight.data.copy_(ref.score.weight.data.float())
    scorer = rt.NemotronMistral3Reranker.__new__(rt.NemotronMistral3Reranker)
    scorer.torch, scorer.device, scorer.model = torch, "cpu", ours
    rows = [[5, 9, 3, 7, 12, 4], [6, 2, 8], [13, 12, 14, 15]]
    with torch.inference_mode():
        ids, mask = batch(rows, 11, "right")
        expected = ref(input_ids=ids, attention_mask=mask).logits[:, 0].tolist()
        got = scorer.single_logits(ids.tolist(), mask.tolist())
        alone = [scorer.single_logits([row], [[1] * len(row)])[0] for row in rows]
        # The reference path on one unpadded pair (transformers may drop an all-ones mask;
        # reported, not asserted: the runtime always materializes the mask).
        single = torch.tensor([rows[0]])
        reference_alone = (
            ref(input_ids=single, attention_mask=torch.ones_like(single))
            .logits[0, 0]
            .item()
        )
        hidden = rt.bidirectional_hidden(ours.model, ids, mask, torch)
        hand = hand_mean_pool_head(
            hidden.tolist(), mask.tolist(), ours.score.weight[0].tolist()
        )
    return {
        "reference_vs_ours": diff(expected, got),
        "alone_vs_batch": diff(alone, got),
        "hand_vs_ours": diff(hand, got),
        "reference_unpadded_vs_padded": abs(reference_alone - expected[0]),
    }


def nemotron_embed(models):
    from transformers import AutoModel, Ministral3Config

    from scripts import rag_embed_worker_nemotron as embed

    torch.manual_seed(3)
    config = Ministral3Config(
        vocab_size=48,
        hidden_size=16,
        intermediate_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        head_dim=4,
        is_causal=False,
        pad_token_id=11,
    )
    config._attn_implementation = "sdpa"
    ref = AutoModel.from_config(config).eval()
    model = embed.NemotronEmbedder.__new__(embed.NemotronEmbedder)
    from transformers.models.ministral3.modeling_ministral3 import Ministral3Model

    ours = Ministral3Model(config).eval()
    for layer in ours.layers:
        layer.self_attn.is_causal = False
    ours.load_state_dict(ref.state_dict())
    model.torch, model.device, model.model = torch, "cpu", ours
    rows = [[5, 9, 3, 7, 12, 4], [6, 2, 8], [13, 12, 14, 15]]
    with torch.inference_mode():
        ids, mask = batch(rows, 11, "left")
        hidden = ref(input_ids=ids, attention_mask=mask).last_hidden_state
        expected = (
            hidden.masked_fill(~mask[..., None].bool(), 0.0).sum(1)
            / mask.sum(1)[..., None]
        )
        expected = torch.nn.functional.normalize(expected, p=2, dim=-1).tolist()
        right_ids, right_mask = batch(rows, 11, "right")
        pooled = model.pooled(right_ids.tolist(), right_mask.tolist())
    got = [embed.normalized(row, 16) for row in pooled]
    mrl = [embed.normalized(row, 8) for row in pooled]
    hand = []
    for row in pooled:
        head = row[:8]
        norm = math.sqrt(sum(v * v for v in head))
        hand.append([v / norm for v in head])
    return {
        "reference_vs_ours": max(diff(a, b) for a, b in zip(expected, got)),
        "mrl_hand_vs_ours": max(diff(a, b) for a, b in zip(hand, mrl)),
        "unit_norm": max(abs(1 - math.sqrt(sum(v * v for v in r))) for r in got + mrl),
    }


def main():
    stack = sys.argv[1]
    models = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "models"
    torch.set_num_threads(1)
    checks = (
        {"llama_nemotron": llama_nemotron, "qwen_vl": qwen_vl}
        if stack == "tf4"
        else {"nemotron_mistral3": nemotron_mistral3, "nemotron_embed": nemotron_embed}
    )
    report = {"tolerance": TOL}
    for name, check in checks.items():
        try:
            report[name] = check(models)
        except Exception as error:  # reported, the wrapper fails on it
            report[name] = {"error": f"{type(error).__name__}: {error}"[:300]}
    print(json.dumps(report))


if __name__ == "__main__":
    main()
