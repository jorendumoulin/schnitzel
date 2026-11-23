# TinyStories on ExecuTorch

Karpathy's [TinyStories](https://huggingface.co/karpathy/tinyllamas) Llama 2
checkpoints (llama2.c), exported to ExecuTorch with int8 weights and run from a
small C++ program on the host.

- `export.py`: re-implements the model in plain PyTorch (no custom ops), applies
  per-channel symmetric int8 weight quantization (activations stay fp32), and
  exports a single-token decode step with an internal KV cache:
  `forward(token: i64[1], pos: i64[1]) -> logits: f32[32000]`.
- `main.cpp` / `tokenizer.h`: a llama2.c-style BPE tokenizer, a sampler, and a
  generation loop on `executorch::extension::Module`.
- `CMakeLists.txt`: links against the prebuilt runtime in the executorch pip
  wheel, so the runtime version always matches the exporter.

## Usage

```sh
# Downloads stories15M.pt + tokenizer.bin into artifacts/, writes stories15M_int8.pte
pixi run python examples/tinystories/export.py            # --quant fp32 for a float baseline

pixi run cmake -S examples/tinystories -B build/tinystories -G Ninja
pixi run cmake --build build/tinystories

A=examples/tinystories/artifacts
./build/tinystories/tinystories $A/stories15M_int8.pte $A/tokenizer.bin             # interactive
./build/tinystories/tinystories $A/stories15M_int8.pte $A/tokenizer.bin -t 0 -p "Once"  # greedy, one shot
```

The runtime writes some cpuinfo log lines to stderr; add `2>/dev/null` to hide them.

TinyStories is a story-completion model, not a chat model. In interactive mode
each line you type starts a new story, which the model continues until it emits
BOS or reaches 256 tokens.

## Status

- Greedy output of both `stories15M_int8.pte` and `stories15M_fp32.pte` matches
  the eager PyTorch model token-for-token. Int8 against fp32 logits: about 2.5%
  mean relative max error, with identical greedy text.
- int8 `.pte` is 15.5 MB (fp32 is 60.9 MB). The embedding and output head share
  one int8 tensor.
- "Weight-only" means the int8 weights are cast to fp32 inside the graph
  (`_to_copy`) before a float `linear`, so no integer arithmetic happens yet.
  Real int8 compute (a8w8) needs quantized ops or a delegate.

## Offload flow: export_llm + `schnitzel::int8_linear`

The path towards running linear layers on an accelerator. executorch's
`export_llm` builds the model (custom SDPA + KV cache, batched prefill, int8
embedding, XNNPACK for elementwise ops), and one extra source transform replaces
every `nn.Linear` (attention, FFN, output head) with the custom op
`schnitzel::int8_linear`: int8 per-channel weights, fp32 activations, the same
op for matrix-vector (decode) and matrix-matrix (prefill).

| File | Role |
|---|---|
| `schnitzel_ops.py` | Op definition, eager reference, `replace_linear_with_int8_linear` |
| `export_custom.py` | `export_llm` with that transform appended |
| `export_llm/stories15M_int8_linear.yaml` | Export config (stops on BOS, like TinyStories stories end) |
| `runner/kernels/linear_q8.h` | Compute boundary: one C function, no executorch types |
| `runner/kernels/linear_q8_cpu.cpp` | CPU implementation (reference/baseline); swap via `LINEAR_Q8_IMPL` |
| `runner/kernels/int8_linear_op.cpp` | ExecuTorch kernel: checks, output resize, registration |
| `runner/main.cpp` | `tinystories_llm`: interactive or one-shot, stats JSON, ETDump |
| `analyze.py` | Per-phase breakdown (linear / attention / XNNPACK / copies / interpreter / runner) + roofline |
| `etdump_to_perfetto.py` | ETDump -> Perfetto trace |
| `viz.py` | Graph at a stage (exported / edge / lowered) in Model Explorer |
| `justfile` | Ties it together |

```sh
J="just -f examples/tinystories/justfile"
$J export                            # artifacts/stories15M_int8_linear.pte
$J runtime aarch64; $J runtime aarch64-prof   # executorch from the submodule, once
$J runner aarch64;  $J runner aarch64-prof    # after changing kernels/ or main.cpp
$J deploy                            # to kv260:~/tinystories/llm
$J chat                              # interactive on the board
$J profile-board                     # build/traces/*.{etdp,stats.json,breakdown.json,trace.json}
$J viz [exported|edge|lowered]       # graph in Model Explorer (browser, localhost:8080)
```

`viz` stages: `exported` is the graph after all source transforms (the
`Int8Linear` replacements are visible per module path), `edge` is right after
`to_edge` (before XNNPACK partitioning; that is what the ETRecord stores), and
`lowered` is the final program with `executorch_call_delegate` nodes, captured
by `export_custom.py` as `<model>.lowered.json`.

On the host: `$J runtime host-prof && $J runner host-prof && $J profile-host`.

An accelerator implementation is a new source file implementing `linear_q8.h`,
built with `$J runner aarch64 kernels/linear_q8_<name>.cpp`; the `.pte` does
not change.

Notes:
- `tinystories_llm` needs `tokenizer.model` (SentencePiece). executorch's
  tokenizer loader does not read llama2.c's original `tokenizer.bin`.
- Profiling builds (`*-prof`) have about 15% overhead; use them for
  proportions, the normal build for absolute speed.
- `analyze.py` treats the first execute call as the whole prefill, which holds
  as long as the prompt fits in one prefill chunk.
