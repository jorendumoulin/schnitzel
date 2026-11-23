"""Convert an ETDump (.etdp) into a Chrome/Perfetto trace (open in ui.perfetto.dev).

    python etdump_to_perfetto.py etdump.etdp model.pte -o trace.json

Operator names come from the .pte's execution plan (no ETRecord needed):
OPERATOR_CALL / DELEGATE_CALL events carry (chain, instruction) ids that index
into it. Events logged from inside a delegate (e.g. XNNPACK's per-op timings)
go on a separate track, since their timestamps are reconstructed by the
backend and can overlap the enclosing DELEGATE_CALL slightly.

Also prints per-op totals, split into the first execute call of each method
(the prefill, for LLM runners) and all later ones (decode steps).
"""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from executorch.devtools.etdump.serialize import deserialize_from_etdump_flatcc
from executorch.exir._serialize._program import deserialize_pte_binary
from executorch.exir.schema import DelegateCall, KernelCall

RUNTIME_TID, DELEGATE_TID = 1, 2
# Spans that enclose the per-op events; kept in the trace, left out of the totals.
CONTAINER_EVENTS = ("Program::", "Method::")


def instruction_names(pte: Path) -> dict[str, dict[tuple[int, int], str]]:
    """Per method: (chain_index, instruction_id) -> human-readable op name."""
    program = deserialize_pte_binary(pte.read_bytes()).program
    names = {}
    for plan in program.execution_plan:
        table = {}
        for ci, chain in enumerate(plan.chains):
            for ii, instr in enumerate(chain.instructions):
                args = instr.instr_args
                if isinstance(args, KernelCall):
                    op = plan.operators[args.op_index]
                    table[(ci, ii)] = op.name + (f".{op.overload}" if op.overload else "")
                elif isinstance(args, DelegateCall):
                    table[(ci, ii)] = f"delegate:{plan.delegates[args.delegate_index].id}"
        names[plan.name] = table
    return names


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("etdump", type=Path)
    ap.add_argument("pte", type=Path)
    ap.add_argument("-o", "--output", type=Path, default=Path("trace.json"))
    ap.add_argument("--top", type=int, default=12, help="ops to show in the summary")
    args = ap.parse_args()

    etdump = deserialize_from_etdump_flatcc(args.etdump.read_bytes())
    names = instruction_names(args.pte)
    default_method = "forward" if "forward" in names else next(iter(names))

    trace = [
        {"ph": "M", "pid": 1, "name": "process_name", "args": {"name": args.pte.name}},
        {"ph": "M", "pid": 1, "tid": RUNTIME_TID, "name": "thread_name", "args": {"name": "ExecuTorch runtime"}},
        {"ph": "M", "pid": 1, "tid": DELEGATE_TID, "name": "thread_name", "args": {"name": "inside delegates"}},
    ]
    totals = {"first call": defaultdict(float), "later calls": defaultdict(float)}
    calls_per_method = defaultdict(int)
    t0 = None

    for run in etdump.run_data:
        events = [e.profile_event for e in run.events or [] if e.profile_event is not None]
        if not events:
            continue
        method = run.name if run.name in names else default_method
        executes = any(e.name in ("OPERATOR_CALL", "DELEGATE_CALL") for e in events)
        if executes:
            calls_per_method[method] += 1
        phase = "first call" if calls_per_method[method] <= 1 else "later calls"
        table = names[method]
        if t0 is None:
            t0 = min(e.start_time for e in events)

        start, end = min(e.start_time for e in events), max(e.end_time for e in events)
        label = f"{method} #{calls_per_method[method]}" if executes else f"{method} (load)"
        trace.append({"ph": "X", "pid": 1, "tid": RUNTIME_TID, "name": label, "cat": phase,
                      "ts": (start - t0) / 1e3, "dur": (end - start) / 1e3})

        for e in events:
            # Backends (e.g. XNNPACK) log per-op events with the op name in delegate_debug_id_str.
            inside_delegate = e.delegate_debug_id_str is not None or (e.delegate_debug_id_int or -1) >= 0
            # Kernels additionally log a nested event over the same interval as their
            # OPERATOR_CALL ("native_call_<op>" for generated kernels, the bare op name
            # for custom ops like llama::custom_sdpa); keep only the instruction-level one.
            if not inside_delegate and e.name not in ("OPERATOR_CALL", "DELEGATE_CALL") \
                    and not (e.name or "").startswith(CONTAINER_EVENTS):
                continue
            if e.name in ("OPERATOR_CALL", "DELEGATE_CALL"):
                name = table.get((e.chain_index, e.instruction_id), e.name)
            else:
                name = e.name or e.delegate_debug_id_str or f"delegate op {e.delegate_debug_id_int}"
            dur_us = (e.end_time - e.start_time) / 1e3
            trace.append({
                "ph": "X", "pid": 1, "tid": DELEGATE_TID if inside_delegate else RUNTIME_TID,
                "name": name, "cat": phase, "ts": (e.start_time - t0) / 1e3, "dur": dur_us,
                "args": {"chain": e.chain_index, "instruction": e.instruction_id},
            })
            if executes and not inside_delegate and not name.startswith(CONTAINER_EVENTS):
                totals[phase][name] += dur_us

    args.output.write_text(json.dumps({"traceEvents": trace, "displayTimeUnit": "ns"}))
    print(f"wrote {args.output} ({len(trace)} events); open it in https://ui.perfetto.dev")
    for phase, per_op in totals.items():
        total = sum(per_op.values())
        if not total:
            continue
        print(f"\n{phase}: {total / 1e3:.1f} ms in runtime-level ops")
        for name, us in sorted(per_op.items(), key=lambda kv: -kv[1])[: args.top]:
            print(f"  {us / 1e3:9.2f} ms  {100 * us / total:5.1f}%  {name}")


if __name__ == "__main__":
    main()
