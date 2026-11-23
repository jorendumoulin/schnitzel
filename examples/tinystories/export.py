"""Export Karpathy's TinyStories (llama2.c) checkpoints to an ExecuTorch .pte.

The model is re-implemented here in plain PyTorch (~100 lines) instead of going
through executorch's `export_llm`, so the exported graph only contains standard
aten ops that the portable/optimized CPU kernels already provide. No custom ops,
no delegate.

The exported program does a single decode step:

    forward(token: int64[1], pos: int64[1]) -> logits: float32[vocab_size]

The KV cache lives inside the program as mutable buffers, so the runtime just
feeds one token at a time (prompt tokens included) with increasing `pos`.

Backends:

  --backend portable (default): every op runs on the portable/optimized CPU
    kernels. --quant int8 means symmetric per-output-channel int8 weights with
    an fp32 scale per row; activations stay fp32 ("weight-only int8"). The
    weights are converted back to fp32 inside the graph, so this saves storage
    but not memory traffic or compute.

  --backend xnnpack: linear layers are delegated to XNNPACK. --quant int8 means
    dynamic per-token int8 activations with per-channel int8 weights (8da8w),
    computed with XNNPACK's int8 kernels. The token embedding stays fp32 (only
    one row is read per token). Everything else (KV cache, attention glue) runs
    on the CPU kernels as with the portable backend.
"""

import argparse
import math
import urllib.request
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.export import export

CHECKPOINT_URL = "https://huggingface.co/karpathy/tinyllamas/resolve/main/{name}.pt"
TOKENIZER_URL = "https://raw.githubusercontent.com/karpathy/llama2.c/master/tokenizer.bin"


# --------------------------------------------------------------------------- #
# Quantized building blocks
# --------------------------------------------------------------------------- #


def quantize_per_row(w: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Symmetric int8 quantization with one fp32 scale per row."""
    scales = w.abs().amax(dim=1).clamp(min=1e-8) / 127.0
    q = torch.round(w / scales[:, None]).clamp(-127, 127).to(torch.int8)
    return q, scales.to(torch.float32)


class Int8Linear(nn.Module):
    def __init__(self, weight: torch.Tensor):
        super().__init__()
        q, s = quantize_per_row(weight)
        self.register_buffer("weight", q)
        self.register_buffer("scales", s)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # y = x @ (q * s)^T  ==  (x @ q^T) * s   (s is per output channel)
        return F.linear(x, self.weight.to(x.dtype)) * self.scales


class Int8Embedding(nn.Module):
    """Token embedding, quantized per row; also usable as the tied output head."""

    def __init__(self, weight: torch.Tensor):
        super().__init__()
        q, s = quantize_per_row(weight)
        self.register_buffer("weight", q)
        self.register_buffer("scales", s)

    def forward(self, tokens: torch.Tensor) -> torch.Tensor:
        rows = F.embedding(tokens, self.weight).to(torch.float32)
        return rows * F.embedding(tokens, self.scales[:, None])

    def as_logits(self, x: torch.Tensor) -> torch.Tensor:
        return F.linear(x, self.weight.to(x.dtype)) * self.scales


class FloatEmbedding(nn.Module):
    def __init__(self, weight: torch.Tensor):
        super().__init__()
        self.weight = nn.Parameter(weight, requires_grad=False)

    def forward(self, tokens: torch.Tensor) -> torch.Tensor:
        return F.embedding(tokens, self.weight)

    def as_logits(self, x: torch.Tensor) -> torch.Tensor:
        return F.linear(x, self.weight)


def make_linear(weight: torch.Tensor, quant: str) -> nn.Module:
    if quant == "int8":
        return Int8Linear(weight)
    lin = nn.Linear(weight.shape[1], weight.shape[0], bias=False)
    lin.weight = nn.Parameter(weight, requires_grad=False)
    return lin


# --------------------------------------------------------------------------- #
# Llama (llama2.c flavour)
# --------------------------------------------------------------------------- #


class RMSNorm(nn.Module):
    def __init__(self, weight: torch.Tensor, eps: float = 1e-5):
        super().__init__()
        self.weight = nn.Parameter(weight, requires_grad=False)
        self.eps = eps

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * self.weight


def apply_rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    # x: (n_heads, head_dim); rotates interleaved pairs (x0, x1), (x2, x3), ...
    x = x.reshape(x.shape[0], -1, 2)
    xr, xi = x[..., 0], x[..., 1]
    out_r = xr * cos - xi * sin
    out_i = xr * sin + xi * cos
    return torch.stack([out_r, out_i], dim=-1).flatten(-2)


class Block(nn.Module):
    def __init__(self, sd: dict, i: int, args: dict, quant: str):
        super().__init__()
        p = f"layers.{i}."
        self.n_heads = args["n_heads"]
        self.head_dim = args["dim"] // args["n_heads"]
        self.attention_norm = RMSNorm(sd[p + "attention_norm.weight"])
        self.ffn_norm = RMSNorm(sd[p + "ffn_norm.weight"])
        self.wq = make_linear(sd[p + "attention.wq.weight"], quant)
        self.wk = make_linear(sd[p + "attention.wk.weight"], quant)
        self.wv = make_linear(sd[p + "attention.wv.weight"], quant)
        self.wo = make_linear(sd[p + "attention.wo.weight"], quant)
        self.w1 = make_linear(sd[p + "feed_forward.w1.weight"], quant)
        self.w2 = make_linear(sd[p + "feed_forward.w2.weight"], quant)
        self.w3 = make_linear(sd[p + "feed_forward.w3.weight"], quant)
        cache_shape = (self.n_heads, args["max_seq_len"], self.head_dim)
        self.register_buffer("k_cache", torch.zeros(cache_shape), persistent=False)
        self.register_buffer("v_cache", torch.zeros(cache_shape), persistent=False)

    def forward(self, x, pos, cos, sin, mask):
        # x: (1, dim)
        h = self.attention_norm(x)
        q = apply_rope(self.wq(h).view(self.n_heads, self.head_dim), cos, sin)
        k = apply_rope(self.wk(h).view(self.n_heads, self.head_dim), cos, sin)
        v = self.wv(h).view(self.n_heads, self.head_dim)

        # Write this step's k/v into the cache at `pos` (index_put on a buffer).
        self.k_cache[:, pos] = k.unsqueeze(1)
        self.v_cache[:, pos] = v.unsqueeze(1)

        # (n_heads, 1, hd) @ (n_heads, hd, T) -> (n_heads, 1, T)
        scores = torch.bmm(q.unsqueeze(1), self.k_cache.transpose(1, 2))
        scores = scores / math.sqrt(self.head_dim)
        scores = scores.masked_fill(mask, float("-inf"))
        attn = torch.bmm(F.softmax(scores, dim=-1), self.v_cache)  # (n_heads, 1, hd)
        x = x + self.wo(attn.reshape(1, -1))

        h = self.ffn_norm(x)
        return x + self.w2(F.silu(self.w1(h)) * self.w3(h))


class TinyLlama(nn.Module):
    def __init__(self, sd: dict, args: dict, quant: str):
        super().__init__()
        self.max_seq_len = args["max_seq_len"]
        emb = sd["tok_embeddings.weight"]
        assert torch.equal(emb, sd["output.weight"]), "expected tied embeddings"
        self.embedding = Int8Embedding(emb) if quant == "int8" else FloatEmbedding(emb)
        self.layers = nn.ModuleList(
            Block(sd, i, args, quant) for i in range(args["n_layers"])
        )
        self.norm = RMSNorm(sd["norm.weight"])

        head_dim = args["dim"] // args["n_heads"]
        freqs = 1.0 / (10000.0 ** (torch.arange(0, head_dim, 2).float() / head_dim))
        angles = torch.outer(torch.arange(self.max_seq_len).float(), freqs)
        self.register_buffer("freqs_cos", torch.cos(angles), persistent=False)
        self.register_buffer("freqs_sin", torch.sin(angles), persistent=False)
        self.register_buffer(
            "positions", torch.arange(self.max_seq_len), persistent=False
        )

    def forward(self, token: torch.Tensor, pos: torch.Tensor) -> torch.Tensor:
        x = self.embedding(token)  # (1, dim)
        cos = F.embedding(pos, self.freqs_cos)  # (1, head_dim/2), broadcasts over heads
        sin = F.embedding(pos, self.freqs_sin)
        mask = self.positions > pos  # True = future position, not attended to
        for layer in self.layers:
            x = layer(x, pos, cos, sin, mask)
        return self.embedding.as_logits(self.norm(x)).view(-1)


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def fetch(url: str, dst: Path) -> Path:
    if not dst.exists():
        print(f"downloading {url}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(url, dst)
    return dst


def load(checkpoint: Path, quant: str) -> TinyLlama:
    ck = torch.load(checkpoint, map_location="cpu", weights_only=True)
    sd = {k.removeprefix("_orig_mod."): v.float() for k, v in ck["model"].items()}
    args = ck["model_args"]
    assert args["n_kv_heads"] == args["n_heads"], "GQA not supported"
    print(f"model args: {args}")
    return TinyLlama(sd, args, quant).eval()


def lower_portable(model: TinyLlama, example: tuple):
    from executorch.exir import EdgeCompileConfig, to_edge_transform_and_lower

    with torch.no_grad():
        ep = export(model, example, strict=True)
    # Keep aten.linear as a single op. By default it is decomposed into
    # permute_copy(weight) + mm, which materializes a transposed copy of every
    # weight matrix on every call (~37 MB/token for the 32000x288 output head),
    # making that copy, not the matmul, the dominant cost.
    linear = torch.ops.aten.linear.default
    config = EdgeCompileConfig(preserve_ops=[linear], _core_aten_ops_exception_list=[linear])
    return to_edge_transform_and_lower(ep, compile_config=config).to_executorch()


def lower_xnnpack(model: TinyLlama, example: tuple, quant: str):
    from executorch.backends.xnnpack.partition.xnnpack_partitioner import XnnpackPartitioner
    from executorch.exir import EdgeCompileConfig, to_edge_transform_and_lower

    with torch.no_grad():
        ep = export(model, example, strict=False)
        if quant == "int8":
            from executorch.backends.xnnpack.quantizer.xnnpack_quantizer import (
                XNNPACKQuantizer,
                get_symmetric_quantization_config,
            )
            from torchao.quantization.pt2e.quantize_pt2e import convert_pt2e, prepare_pt2e

            quantizer = XNNPACKQuantizer().set_global(
                get_symmetric_quantization_config(is_per_channel=True, is_dynamic=True)
            )
            m = prepare_pt2e(ep.module(), quantizer)
            m(*example)  # dynamic activation quant: one pass to observe the weights
            m = convert_pt2e(m)
            # The calibration pass wrote into the KV cache; export it empty.
            for name, buf in m.named_buffers():
                if name.endswith(("k_cache", "v_cache")):
                    buf.zero_()
            ep = export(m, example, strict=False)

    config = EdgeCompileConfig(_check_ir_validity=quant == "fp32", _skip_dim_order=True)
    edge = to_edge_transform_and_lower(ep, partitioner=[XnnpackPartitioner()], compile_config=config)
    return edge.to_executorch()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", default="stories15M", help="stories15M/42M/110M")
    ap.add_argument("--quant", choices=["int8", "fp32"], default="int8")
    ap.add_argument("--backend", choices=["portable", "xnnpack"], default="portable")
    ap.add_argument("--out-dir", type=Path, default=Path(__file__).parent / "artifacts")
    args = ap.parse_args()

    ckpt = fetch(CHECKPOINT_URL.format(name=args.model), args.out_dir / f"{args.model}.pt")
    fetch(TOKENIZER_URL, args.out_dir / "tokenizer.bin")

    example = (torch.tensor([1], dtype=torch.long), torch.tensor([0], dtype=torch.long))
    if args.backend == "portable":
        program = lower_portable(load(ckpt, args.quant), example)
        suffix = ""
    else:
        program = lower_xnnpack(load(ckpt, "fp32"), example, args.quant)
        suffix = "_xnnpack"

    out = args.out_dir / f"{args.model}_{args.quant}{suffix}.pte"
    out.write_bytes(program.buffer)
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
