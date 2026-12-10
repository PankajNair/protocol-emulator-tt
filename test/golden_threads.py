# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Two-thread architectural model (docs/threads.md) on top of
golden_model.py: one SequencerState per thread for what each thread owns
(PC, R0-R3, flag, return stack), one copy of what they share (data
memory, pin modes/levels, uo_out, the sticky debug flags), and the
THREAD opcode's TSTART/TSTOP/TID.

Instruction-level, like golden_model: it does not schedule. The caller
(test_random_threads.py) says which thread commits next -- the RTL's
order -- and when that instruction entered EXECUTE, which is all a
WAIT/IN/INB outcome depends on: a parked instruction samples its pin
and counts its timeout from its own first EXECUTE cycle, as it would
alone (docs/threads.md rule 4). The scheduler's own rules are checked
separately (formal properties); this model checks that every commit does
exactly what the ISA says to the right thread's state, and nothing to
the other thread's.
"""

from __future__ import annotations

from copy import deepcopy

import isa_asm as asm
from golden_model import SequencerState, _decode, step

_SHARED = ("data_mem", "pin_mode", "pin_drv", "uo_out", "illegal_op_flag", "call_ret_misuse_flag")


class ThreadedState:
    def __init__(self):
        self.t = [SequencerState.reset(), SequencerState.reset()]
        self.running = [True, False]  # after START: thread 0 runs from word 0

    def clone(self) -> "ThreadedState":
        return deepcopy(self)

    @property
    def shared(self) -> SequencerState:
        return self.t[0]  # shared fields are kept identical in both

    @property
    def halted(self) -> bool:
        return not any(self.running)

    def _share_from(self, k: int) -> None:
        for f in _SHARED:
            setattr(self.t[1 - k], f, deepcopy(getattr(self.t[k], f)))


def step_thread(state: ThreadedState, k: int, word: int, io_read=None, abs_cycle=None) -> ThreadedState:
    """Thread k commits `word`. Returns the new state."""
    s = state.clone()
    me, other = s.t[k], s.t[1 - k]
    d = _decode(word)
    if d["opcode"] == asm.OP_THREAD:
        cond = d["cond"]
        if cond == asm.TH_START:
            other.pc = d["addr"]
            other.ret_depth = 0
            s.running[1 - k] = True
        elif cond == asm.TH_STOP:
            s.running[1 - k] = False
        elif cond == asm.TH_TID:
            me.flag = bool(k)
        else:
            me.illegal_op_flag = True
        me.pc = (me.pc + 1) & 0x1FF
    else:
        new, _cycles = step(me, word, io_read=io_read, abs_cycle=abs_cycle)
        if new.halted:  # HALT stops this thread only
            new.halted = False
            s.running[k] = False
        s.t[k] = new
    s._share_from(k)
    return s
