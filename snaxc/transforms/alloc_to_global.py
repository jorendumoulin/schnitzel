from dataclasses import dataclass

from xdsl.context import Context
from xdsl.dialects import builtin, memref
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)
from xdsl.traits import SymbolTable
from xdsl.utils.hints import isa


class AllocToGlobal(RewritePattern):
    """
    Convert memref allocs to empty statically scheduled memref globals.

    Applies to every alloc without a specified memory space. There is no allocator in a
    bare-metal binary, so an alloc that survives this pass lowers to a `malloc` that returns
    nothing usable -- the buffer reads as zeros and the kernel writing it appears to have
    done nothing.

    This used to convert only allocs used by a terminator, i.e. buffers the function
    returns. That was enough while every generated function computed one thing and returned
    it, and silently wrong as soon as one had an *internal* temporary: a fused block whose
    intermediates stay inside the function had its accelerator results land in an
    unallocated buffer, and it produced zeros with no diagnostic. Allocs that do carry a
    memory space are left alone -- those have a real allocator (see the L1 allocation
    passes) and must not become globals.

    An alloc inside a loop becomes one global reused across iterations, which is what a
    stack slot would do: each iteration's use completes before the next begins.
    """

    # keep track of index to give memref globals a name
    index: int = 0

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: memref.AllocOp, rewriter: PatternRewriter):
        # Allocs carrying a memory space belong to a real allocator (snax-allocate places
        # the L1 ones in TCDM), not here.
        if op.memref.type.memory_space != builtin.NoneAttr():
            return

        # get module op
        module_op = op
        while not isinstance(module_op, builtin.ModuleOp):
            assert module_op is not None
            module_op = module_op.parent_op()

        symbol_table = module_op.get_trait(SymbolTable)
        assert symbol_table

        # create global symbol name
        global_sym_name = "_static_const_" + str(self.index)
        self.index = self.index + 1

        # check if it is not in the symbol table
        assert SymbolTable.lookup_symbol(module_op, global_sym_name) is None

        # create global
        # FIXME: this is initialized to the magic value of 77 to avoid
        # uniintialized variables which are currently very slow. see:
        # https://github.com/KULeuven-MICAS/snax_cluster/issues/532
        memref_type = op.results[0].type
        assert isa(memref_type, builtin.MemRefType[builtin.IntegerType])
        memref_global = memref.GlobalOp.get(
            builtin.StringAttr(global_sym_name),
            memref_type,
            initial_value=builtin.DenseIntOrFPElementsAttr.from_list(
                builtin.TensorType(memref_type.element_type, memref_type.get_shape()), [77]
            ),
            alignment=op.alignment.value.data if op.alignment is not None else None,
        )
        SymbolTable.insert_or_update(module_op, memref_global)

        # remove all the deallocs
        deallocs = [
            user_op.operation for user_op in op.results[0].uses if isinstance(user_op.operation, memref.DeallocOp)
        ]
        for dealloc in deallocs:
            rewriter.erase_op(dealloc)

        # replace op by get global
        memref_get = memref.GetGlobalOp(global_sym_name, op.results[0].type)

        rewriter.replace_op(op, memref_get)


@dataclass(frozen=True)
class AllocToGlobalPass(ModulePass):
    """
    Convert all present memref.allocs into statically scheduled memref.globals
    """

    name = "alloc-to-global"

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        PatternRewriteWalker(AllocToGlobal()).rewrite_module(op)
