from abc import ABC, abstractmethod

from xdsl.ir import Operation

from snaxc.hw.system import Accelerator
from snaxc.ir.dart.access_pattern import Schedule, Template


class TemplatedAccelerator(Accelerator, ABC):
    """An accelerator the dart scheduler can target.

    Two things make an accelerator schedulable: a *template*, describing the access pattern
    one invocation covers, and a rule for reordering a schedule so the operands arrive the
    way the datapath consumes them. Passes used to test for the concrete accelerator classes
    they knew about, which meant adding an accelerator required editing them; testing for
    this base instead means it does not.
    """

    @abstractmethod
    def get_template(self, op: Operation) -> Template:
        """The access pattern one accelerator invocation covers."""

    def transform_schedule(self, sched: Schedule) -> Schedule:
        """Reorder a schedule to match how the datapath reads its operands.

        The identity is right for any accelerator that consumes its operands in the order
        they are laid out; override where it does not (the tensor array reads B transposed).
        """
        return sched
