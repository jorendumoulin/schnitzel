"""Show the graph of an exported model in Model Explorer.

    python viz.py artifacts/stories15M_int8_linear.etrecord --stage exported|edge
    python viz.py artifacts/stories15M_int8_linear.lowered.json
    ... [--json out.json] [--port 8080] [--no-browser]

Stages (written by export_custom.py when debug.generate_etrecord is on):
  exported  (.etrecord) after torch.export with all source transforms applied
            (schnitzel::int8_linear, custom SDPA, quantized embedding)
  edge      (.etrecord) edge dialect, right after to_edge, before partitioning
  lowered   (.lowered.json) the final program: XNNPACK subgraphs collapsed into
            executorch_call_delegate nodes, out-variants, memory planning

Without --json this starts a local Model Explorer server and opens it in the
browser; nodes are grouped by module path (TransformerBlock_0/.../Int8Linear_wq).
"""

import argparse
import json
import logging
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).parent))
import schnitzel_ops  # noqa: E402,F401  (registers schnitzel::int8_linear for deserialization)
from executorch.extension.llm.custom_ops import custom_ops  # noqa: E402,F401  (llama::custom_sdpa, ...)


def _describe_outputs(self, fx_node, node):
    """Replacement for the adapter's output description, which breaks on dynamic
    shapes: symbolic scalars (SymInt from sym_size/item, SymBool from shape
    checks) and lists of tensors with symbolic dims."""
    from model_explorer import pytorch_exported_program_adapter_impl as adapter

    val = fx_node.meta.get("val")
    if val is None:
        return
    for i, v in enumerate(val if isinstance(val, (tuple, list)) else [val]):
        if v is None:
            continue
        desc = f"{v.dtype}{list(v.shape)}" if isinstance(v, torch.Tensor) else f"{type(v).__name__}: {v}"
        node.outputsMetadata.append(adapter.MetadataItem(id=str(i), attrs=[adapter.KeyValue(key="tensor_shape", value=desc)]))


def model_explorer_config(program, label: str):
    # model_explorer directly: executorch.devtools.visualization imports a module
    # that current model_explorer releases renamed.
    import model_explorer
    from model_explorer import pytorch_exported_program_adapter_impl as adapter

    adapter.PytorchExportedProgramAdapterImpl.add_outputs_metadata = _describe_outputs
    return model_explorer.config().add_model_from_pytorch(label, exported_program=program)


def save_json(cfg, label: str, path: Path) -> None:
    """Graph JSON that the Model Explorer GUI can open (layout of executorch's
    visualization_utils._save_model_as_json)."""
    graphs = json.loads(json.loads(cfg.get_transferrable_data()["graphs_list"])[0])["graphs"]
    for g in graphs:
        g["collectionLabel"] = label
    path.write_text(json.dumps({"label": label, "graphs": graphs,
                                "graphsWithLevel": [{"graph": g, "level": i} for i, g in enumerate(graphs)]}))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("input", type=Path, help=".etrecord or .lowered.json")
    ap.add_argument("--stage", choices=["exported", "edge"], default="exported", help="for .etrecord input")
    ap.add_argument("--json", type=Path, help="write graph JSON instead of starting the server")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--no-browser", action="store_true", help="serve without opening a browser")
    args = ap.parse_args()

    import model_explorer

    if args.input.suffix == ".json":
        cfg = model_explorer.config().add_model_from_path(str(args.input.resolve()))
    else:
        from executorch.devtools.etrecord import parse_etrecord

        logging.disable(logging.WARNING)  # deserialization logs one line per unbacked symbol
        record = parse_etrecord(str(args.input))
        program = record.exported_program if args.stage == "exported" else record.edge_dialect_program
        if isinstance(program, dict):
            program = program["forward"]
        label = f"{args.input.stem} ({args.stage})"
        cfg = model_explorer_config(program, label)
        if args.json:
            save_json(cfg, label, args.json)
            print(f"wrote {args.json}")
            return
    model_explorer.visualize_from_config(config=cfg, port=args.port, no_open_in_browser=args.no_browser)


if __name__ == "__main__":
    main()
