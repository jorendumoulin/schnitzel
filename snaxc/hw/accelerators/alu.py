from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Self

from xdsl.ir import Operation
from xdsl.ir.affine import AffineDimExpr, AffineMap

from snaxc.hw.streamers.streamers import Streamer
from snaxc.hw.templated_accelerator import TemplatedAccelerator
from snaxc.ir.dart.access_pattern import Schedule, Template, TemplatePattern


@dataclass
class Alu(TemplatedAccelerator):
    """Accelerator interface class for the AluAccelerator (the vector unit).

    The tensor array's counterpart in a fused feed-forward block: `lanes` INT32 lanes doing
    one elementwise operation per element per cycle, with no reduction and no reuse. The
    activation and the gate multiply of a SwiGLU live here, because elementwise work on a
    systolic array wastes the array -- its whole value is reuse, and there is none.

    Three streamers, matching the RTL: A and B read, C reads-or-writes. Each carries two
    temporal dims, so an operand can be a strided *view* of a larger buffer -- which is what
    lets the two halves of a concatenated `[gate | up]` projection be consumed in place
    rather than de-interleaved into contiguous buffers first.
    """

    name = "alu"
    lanes: int
    elem_bits: int
    ops: tuple[str, ...]
    a: Streamer
    b: Streamer
    c: Streamer

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> Self:
        return cls(
            lanes=params["lanes"],
            elem_bits=params.get("elem_bits", 32),
            ops=tuple(str(params.get("ops", "")).split(",")) if params.get("ops") else (),
            a=Streamer.from_params(params["a"], "a"),
            b=Streamer.from_params(params["b"], "b"),
            c=Streamer.from_params(params["c"], "c"),
        )

    @property
    def streamers(self) -> Sequence[Streamer]:
        return (self.a, self.b, self.c)

    def launch_param(self) -> str:
        return "start"

    def param_values(self) -> dict[str, int]:
        """CSR field -> address. The order here *is* the RTL's `CsrVals` bundle order, and
        a mismatch is silent: the accelerator would be configured with the right values in
        the wrong registers and simply compute something else."""
        base = 0x900
        csrs: list[str] = []
        for streamer in self.streamers:
            csrs.append(streamer.addr_params())
            csrs.extend(streamer.ts_params())
            csrs.extend(streamer.ub_params())
            csrs.extend(streamer.ss_params())
        # The scalar configuration the datapath needs, between the streamers and the launch
        # register -- see AluAccelerator.CsrVals.
        csrs.extend(("select", "shift", "mode", "spatial_dim_mask"))
        csrs.append(self.launch_param())
        return {param: base + idx for idx, param in enumerate(csrs)}

    def barrier_address(self) -> int:
        return self.param_values()[self.launch_param()]

    # Dart Template For Scheduler
    def get_template(self, op: Operation) -> Template:
        """One lane per element, every operand indexed identically.

        Deliberately 1-D: the unit has no reduction dimension and no second spatial axis, so
        a wider template would let the scheduler find reuse the datapath cannot exploit and
        promise a throughput it does not have. The operand count follows the op, because a
        unary pass (`silu`, `requantI8`) reads no B.
        """
        d0 = AffineDimExpr(0)
        pattern = AffineMap(1, 0, (d0,))
        return Template(TemplatePattern((self.lanes,), pattern) for _ in op.operands)

    def transform_schedule(self, sched: Schedule) -> Schedule:
        """Identity: an elementwise operand needs no reordering, unlike the tensor array's
        B, which is consumed transposed."""
        return sched

    def streamer_operand_order(self, n_operands: int) -> Sequence[int]:
        """A unary pass has no B operand, but the B streamer still latches a base address
        when the unit starts. Pointing it at A is harmless -- the datapath ignores B for a
        unary op -- and it keeps the *output* on the C streamer, which is what matters."""
        if n_operands == 2:
            return (0, 0, 1)
        return tuple(range(n_operands))

    def extra_setup_values(self, op: Operation) -> Sequence[tuple[str, int]]:
        """The datapath configuration: which operation, and in what fixed-point format.

        Read from the body rather than from an annotation -- see
        :mod:`snaxc.hw.accelerators.alu_ops` for why. ``mode`` is 0 (C is written, not
        read-modified: an in-place pass would race the read and write streamers against
        each other), and the spatial mask enables the single spatial dimension the unit has.
        """
        from snaxc.hw.accelerators.alu_ops import recorded

        matched = recorded(op)
        if matched is None:
            raise ValueError(
                f"{op.name} is allocated to the vector unit but carries no datapath "
                f"selector; dispatch-linalg-alu records one when it claims an op, so this "
                f"means the attribute was dropped somewhere in the dart pipeline"
            )
        return (
            ("select", matched.select),
            ("shift", matched.shift),
            ("mode", 0),
            ("spatial_dim_mask", 1),
        )
