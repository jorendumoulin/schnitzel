"""End-to-end breakdown of one LLM generation from an ETDump.

    python analyze.py run.etdp model.pte --stats run.stats.json [--board kv260]

Inputs come from one `tinystories_llm --prompt ... --etdump run.etdp
--stats-json run.stats.json` run. The first execute call is the prefill (all
prompt tokens at once, M = prompt length); every later call is one decode step
(M = 1).

Per phase, wall time is split into:
  linear           schnitzel::int8_linear (the accelerator offload target), or
                   XNNPACK's Fully Connected ops when the linears are delegated
  attention        llama::custom_sdpa + llama::update_cache
  xnnpack          the rest of the delegate calls (elementwise ops, norms, ...)
  copies/views     *_copy, et_view, select, sym_size, ...
  other kernels    remaining CPU kernels (embedding, mean, ...)
  interpreter      time inside Method::execute between instructions
  outside model    runner time not spent in execute (sampling, tokenizer, ...)
and schnitzel::int8_linear gets a roofline check: bytes and FLOPs per call from
the weight shapes in the .pte, against measured ceilings of the board (not
available for XNNPACK linears, whose weights are inside the delegate blob).
"""

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from executorch.devtools.etdump.serialize import deserialize_from_etdump_flatcc
from executorch.exir._serialize._program import deserialize_pte_binary
from executorch.exir.schema import DelegateCall, KernelCall, Tensor

# Measured with a NEON streaming-read / FMA microbenchmark (see README).
CEILINGS = {
    "kv260": {"bw_1t": 2.52e9, "bw_all": 6.96e9, "flops_1t": 4.97e9, "flops_all": 19.9e9, "cores": 4},
}
LINEAR_OP = "schnitzel::int8_linear"
ATTENTION_OPS = ("llama::custom_sdpa", "llama::update_cache")
COPY_OPS = ("_copy", "et_view", "aten::select", "sym_size", "_local_scalar_dense", "executorch_prim::")


@dataclass
class Instr:
    name: str
    category: str
    weight_nk: tuple[int, int] | None = None  # (N, K) for int8_linear


@dataclass
class Phase:
    calls: int = 0
    wall_us: float = 0.0
    by_category: dict = field(default_factory=lambda: defaultdict(float))
    linear_calls: int = 0
    linear_bytes: float = 0.0
    linear_flops: float = 0.0
    linear_op_us: float = 0.0


def categorize(name: str) -> str:
    if name.startswith(LINEAR_OP):
        return "linear"
    if name.startswith(ATTENTION_OPS):
        return "attention"
    if name.startswith("delegate:"):
        return "xnnpack"
    if any(c in name for c in COPY_OPS):
        return "copies/views"
    return "other kernels"


def load_instructions(pte: Path) -> dict[tuple[int, int], Instr]:
    plan = deserialize_pte_binary(pte.read_bytes()).program.execution_plan[0]
    table = {}
    for ci, chain in enumerate(plan.chains):
        for ii, instr in enumerate(chain.instructions):
            a = instr.instr_args
            if isinstance(a, KernelCall):
                op = plan.operators[a.op_index]
                name = op.name + (f".{op.overload}" if op.overload else "")
                nk = None
                if op.name == LINEAR_OP:
                    w = plan.values[a.args[1]].val
                    assert isinstance(w, Tensor)
                    nk = (w.sizes[0], w.sizes[1])
                table[(ci, ii)] = Instr(name, categorize(name), nk)
            elif isinstance(a, DelegateCall):
                name = f"delegate:{plan.delegates[a.delegate_index].id}"
                table[(ci, ii)] = Instr(name, categorize(name))
    return table


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("etdump", type=Path)
    ap.add_argument("pte", type=Path)
    ap.add_argument("--stats", type=Path, required=True, help="--stats-json output of the same run")
    ap.add_argument("--board", choices=sorted(CEILINGS) + ["none"], default="kv260",
                    help="ceilings to compare against; none for machines without measured ceilings")
    ap.add_argument("--json", type=Path, help="also write the breakdown as JSON")
    args = ap.parse_args()

    stats = json.loads(args.stats.read_text())
    prompt_tokens = stats["prompt_tokens"]
    instrs = load_instructions(args.pte)
    etdump = deserialize_from_etdump_flatcc(args.etdump.read_bytes())

    phases = {"prefill": Phase(), "decode": Phase()}
    n_exec = 0
    for run in etdump.run_data:
        events = [e.profile_event for e in run.events or [] if e.profile_event is not None]
        top = [e for e in events if e.name in ("OPERATOR_CALL", "DELEGATE_CALL")]
        execute = [e for e in events if e.name == "Method::execute"]
        if not top or not execute:
            continue
        n_exec += 1
        ph = phases["prefill" if n_exec == 1 else "decode"]
        M = prompt_tokens if n_exec == 1 else 1
        wall = (execute[0].end_time - execute[0].start_time) / 1e3
        ph.calls += 1
        ph.wall_us += wall
        busy = 0.0
        for e in top:
            ins = instrs[(e.chain_index, e.instruction_id)]
            dur = (e.end_time - e.start_time) / 1e3
            busy += dur
            ph.by_category[ins.category] += dur
            if ins.weight_nk:
                N, K = ins.weight_nk
                ph.linear_calls += 1
                ph.linear_op_us += dur
                ph.linear_bytes += N * K + 4 * N + 4 * M * K + 4 * M * N
                ph.linear_flops += 2 * M * N * K
        ph.by_category["interpreter"] += max(0.0, wall - busy)
        # XNNPACK reports its per-op durations; move its matmuls to "linear".
        fc = sum((e.end_time - e.start_time) / 1e3 for e in events
                 if e.delegate_debug_id_str and "Fully Connected" in e.delegate_debug_id_str)
        fc = min(fc, ph.by_category["xnnpack"])
        ph.by_category["xnnpack"] -= fc
        ph.by_category["linear"] += fc

    # Time the runner spent outside execute (sampling, tokenization, bookkeeping).
    total_ms = stats["inference_end_ms"] - stats["inference_start_ms"]
    prefill_ms = stats["prompt_eval_end_ms"] - stats["inference_start_ms"]
    for name, runner_ms in (("prefill", prefill_ms), ("decode", total_ms - prefill_ms)):
        ph = phases[name]
        ph.by_category["outside model"] = max(0.0, runner_ms * 1e3 - ph.wall_us)

    c = CEILINGS.get(args.board)
    report = {}
    order = ["linear", "attention", "xnnpack", "copies/views", "other kernels", "interpreter", "outside model"]
    for name, ph in phases.items():
        if not ph.calls:
            continue
        total = sum(ph.by_category.values())
        tokens = prompt_tokens if name == "prefill" else ph.calls
        print(f"\n== {name}: {ph.calls} execute call(s), {tokens} token(s), "
              f"{total / 1e3:.1f} ms total, {total / 1e3 / tokens:.3f} ms/token ({1e6 * tokens / total:.1f} tok/s)")
        for cat in order:
            us = ph.by_category.get(cat, 0.0)
            print(f"   {cat:14} {us / 1e3:9.2f} ms  {100 * us / total:5.1f}%  {us / 1e3 / tokens:7.3f} ms/token")
        entry = {"calls": ph.calls, "tokens": tokens, "total_ms": total / 1e3,
                 "by_category_ms": {k: ph.by_category.get(k, 0.0) / 1e3 for k in order}}
        report[name] = entry
        if not ph.linear_calls:
            print("   (linear = XNNPACK Fully Connected; bytes/FLOPs unknown from the .pte)")
            continue
        lin_s = ph.linear_op_us / 1e6
        gbs, gflops = ph.linear_bytes / lin_s / 1e9, ph.linear_flops / lin_s / 1e9
        print(f"   int8_linear: {ph.linear_calls} calls, {ph.linear_bytes / 1e6 / ph.calls:.1f} MB and "
              f"{ph.linear_flops / 1e9 / ph.calls:.3f} GFLOP per execute call")
        intensity = ph.linear_flops / ph.linear_bytes
        print(f"     achieved {gbs:.2f} GB/s, {gflops:.2f} GFLOP/s, arithmetic intensity {intensity:.2f} FLOP/B")
        if c:
            bound = "memory" if intensity < c["flops_all"] / c["bw_all"] else "compute"
            print(f"     on {args.board}: {100 * gbs * 1e9 / c['bw_1t']:.0f}% of 1-core / "
                  f"{100 * gbs * 1e9 / c['bw_all']:.0f}% of {c['cores']}-core DRAM bandwidth, "
                  f"{100 * gflops * 1e9 / c['flops_all']:.0f}% of {c['cores']}-core fp32 peak; "
                  f"{bound}-bound (ridge {c['flops_all'] / c['bw_all']:.1f} FLOP/B)")
        entry["int8_linear"] = {"gb_per_s": gbs, "gflop_per_s": gflops, "flop_per_byte": intensity}
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
