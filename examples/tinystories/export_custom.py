"""export_llm with every linear layer routed through schnitzel::int8_linear.

    python examples/tinystories/export_custom.py --config <export_llm yaml> [key=value ...]

Runs executorch's standard export_llm pipeline (model definition, checkpoint
loading, custom SDPA / KV cache, embedding quantization, XNNPACK lowering of the
remaining ops) and appends one source transform: replace_linear_with_int8_linear.
The custom op is not delegated, so it stays a runtime kernel we control.

This hooks into export_llama_lib._get_source_transforms, a private function, so
it is tied to the pinned executorch version.
"""

import argparse
import sys
from pathlib import Path

from omegaconf import OmegaConf

sys.path.insert(0, str(Path(__file__).parent))
import schnitzel_ops  # noqa: E402  (registers the op)

from executorch.examples.models.llama import export_llama_lib  # noqa: E402
from executorch.extension.llm.export.config.llm_config import LlmConfig  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("overrides", nargs="*", help="export_llm config overrides, e.g. export.max_seq_length=512")
    args = ap.parse_args()

    merged = OmegaConf.merge(
        OmegaConf.structured(LlmConfig),
        OmegaConf.load(args.config),
        OmegaConf.from_dotlist(args.overrides),
    )
    config: LlmConfig = OmegaConf.to_object(merged)
    assert not config.quantization.qmode and not config.quantization.pt2e_quantize, (
        "linear layers are quantized by the int8_linear transform; disable qmode/pt2e_quantize"
    )

    get_transforms = export_llama_lib._get_source_transforms

    def with_int8_linear(*a, **kw):
        return get_transforms(*a, **kw) + [schnitzel_ops.replace_linear_with_int8_linear]

    export_llama_lib._get_source_transforms = with_int8_linear

    # Keep the builder to get at the final (lowered) program, which the ETRecord does not store.
    builders = []
    export_llama_impl = export_llama_lib._export_llama

    def capture_builder(cfg):
        builders.append(export_llama_impl(cfg))
        return builders[-1]

    export_llama_lib._export_llama = capture_builder
    export_llama_lib.export_llama(config)

    pte = Path(config.export.output_name)
    if config.debug.generate_etrecord:
        # export_llm always writes "etrecord.bin" beside the model; give it the model's name.
        etrecord = pte.parent / "etrecord.bin"
        if etrecord.exists():
            etrecord.replace(pte.with_suffix(".etrecord"))
            print(f"wrote {pte.with_suffix('.etrecord')}")
        if builders and builders[-1].export_program is not None:
            import viz

            lowered = pte.with_suffix(".lowered.json")
            label = f"{pte.stem} (lowered)"
            program = builders[-1].export_program.exported_program()
            viz.save_json(viz.model_explorer_config(program, label), label, lowered)
            print(f"wrote {lowered}")


if __name__ == "__main__":
    main()
