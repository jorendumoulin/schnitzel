"""Custom ops for offloading LLM compute, plus the source transform that uses them.

schnitzel::int8_linear(x, weight, scales) -> y
    x:       float32 [..., K]   activations
    weight:  int8    [N, K]     symmetric per-output-channel quantized weights
    scales:  float32 [N]        dequantization scale per output channel
    y:       float32 [..., N]   y = x @ (weight * scales[:, None]).T

One op covers both phases of LLM inference: a matrix-vector product during
decode (one token, x is [1, 1, K]) and a matrix-matrix product during prefill
(T prompt tokens, x is [1, T, K]). It is the hook for an accelerator: the
runtime kernel (runner/kernels/) can be swapped without re-exporting.

The eager implementation below is the numerical reference.
"""

import torch
import torch.nn as nn
import torch.nn.functional as F

_lib = torch.library.Library("schnitzel", "DEF")
_lib.define("int8_linear(Tensor x, Tensor weight, Tensor scales) -> Tensor")
_lib.define(
    "int8_linear.out(Tensor x, Tensor weight, Tensor scales, *, Tensor(a!) out) -> Tensor(a!)"
)


def _reference(x: torch.Tensor, weight: torch.Tensor, scales: torch.Tensor) -> torch.Tensor:
    return F.linear(x, weight.to(x.dtype)) * scales


@torch.library.impl(_lib, "int8_linear", "CompositeExplicitAutograd")
def _int8_linear(x, weight, scales):
    return _reference(x, weight, scales)


@torch.library.impl(_lib, "int8_linear.out", "CompositeExplicitAutograd")
def _int8_linear_out(x, weight, scales, *, out):
    out.copy_(_reference(x, weight, scales))
    return out


@torch.library.register_fake("schnitzel::int8_linear")
def _int8_linear_fake(x, weight, scales):
    return x.new_empty((*x.shape[:-1], weight.shape[0]))


def quantize_per_row(w: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Symmetric int8 quantization with one fp32 scale per output row."""
    w = w.detach().float()
    scales = w.abs().amax(dim=1).clamp(min=1e-8) / 127.0
    q = torch.round(w / scales[:, None]).clamp(-127, 127).to(torch.int8)
    return q, scales


class Int8Linear(nn.Module):
    def __init__(self, linear: nn.Linear):
        super().__init__()
        assert linear.bias is None, "bias not supported"
        q, s = quantize_per_row(linear.weight)
        self.register_buffer("weight", q)
        self.register_buffer("scales", s)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.ops.schnitzel.int8_linear(x, self.weight, self.scales)


def replace_linear_with_int8_linear(model: nn.Module) -> nn.Module:
    """Source transform: every nn.Linear (attention, FFN, output head) -> Int8Linear."""
    for name, child in model.named_children():
        if isinstance(child, nn.Linear):
            setattr(model, name, Int8Linear(child))
        else:
            replace_linear_with_int8_linear(child)
    return model
