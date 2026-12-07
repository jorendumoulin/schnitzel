from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence

from xdsl.ir import Operation

from snaxc.hw.streamers.streamers import Streamer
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

    @property
    @abstractmethod
    def streamers(self) -> Sequence[Streamer]:
        """The streamers, in the order their CSRs are laid out."""

    @abstractmethod
    def launch_param(self) -> str:
        """The CSR parameter whose write launches the accelerator."""

    @abstractmethod
    def get_template(self, op: Operation) -> Template:
        """The access pattern one accelerator invocation covers."""

    def schedule_checks(self, op: Operation) -> Sequence[Callable[[Template, Schedule], bool]]:
        """Constraints on a schedule beyond what the template expresses.

        The template says what one invocation covers; these say which of the schedules that
        fit it the datapath can actually run. The scheduler backtracks over the rest, so a
        constraint stated here narrows the search rather than failing it.
        """
        return ()

    def transform_schedule(self, sched: Schedule) -> Schedule:
        """Reorder a schedule to match how the datapath reads its operands.

        The identity is right for any accelerator that consumes its operands in the order
        they are laid out; override where it does not (the tensor array reads B transposed).
        """
        return sched
