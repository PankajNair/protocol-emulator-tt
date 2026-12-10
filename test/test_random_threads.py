# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Random differential test for the two hardware threads (docs/threads.md).

random_threads.py makes a two-thread program; the RTL runs it against
random pin stimulus (io_stimulus.py). Every cycle this harness watches
which thread enters EXECUTE (recording the cycle, which a WAIT/IN/INB
outcome depends on) and which thread commits. Each commit is replayed on
golden_threads.py for that thread, in the RTL's order, and the whole
architectural state is compared: the committing thread's PC, R0-R3,
flag, return stack and running bit, the OTHER thread's untouched state
(isolation), and everything shared -- data memory, pins, uo_out, the
sticky flags.

Not checked here: the scheduler's choice of who goes next and how long
each instruction takes with two threads running; those are formal
properties. This test checks that whatever order the RTL chose, every
instruction did exactly the right thing to exactly the right thread.

Run: make -C test COCOTB_TEST_MODULES=test_random_threads SEEDS=100
"""

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

import isa_asm as asm
import random_gen
import random_threads
from golden_model import _decode
from golden_threads import ThreadedState, step_thread
from io_stimulus import IoStimulus
from test_random import fast_boot, sram_array, _dump_artifacts

S_EXECUTE = 3


async def run_one_seed(dut, seed, max_cycles):
    words = random_threads.generate_program(seed)
    boot_exit_cycle = await fast_boot(dut, words)
    stim = IoStimulus(seed, boot_exit_cycle, max_cycle=max_cycles + 32)

    core = dut.user_project.u_core
    regs = core.u_regfile.regs
    mem = sram_array(dut)
    pin_ctrl = dut.user_project.u_pin_ctrl

    golden = ThreadedState()
    cycle = boot_exit_cycle
    enter_cycle = [None, None]
    pending = None   # (thread, word) committing at the coming edge
    commits = [0, 0]
    trace = []

    def fail(msg):
        report = f"seed={seed} cycle={cycle} commits={commits}\n{msg}\nlast commits:\n" + "\n".join(trace[-12:])
        _dump_artifacts(f"threads_{seed}", words, report)
        assert False, report

    def check(name, rtl, gold):
        if rtl != gold:
            fail(f"{name} mismatch: RTL={rtl!r} golden={gold!r}")

    def check_thread(k, skip_reg=None):
        g = golden.t[k]
        check(f"T{k} pc", int(core.pc_q[k].value), g.pc)
        for i in range(4):
            if i != skip_reg:
                check(f"T{k} R{i}", int(regs[4 * k + i].value), g.regs[i])
        check(f"T{k} flag", int(core.flag_q[k].value), int(g.flag))
        check(f"T{k} ret_depth", int(core.depth_q[k].value), g.ret_depth)
        for j, name in enumerate(("rs0_q", "rs1_q", "rs2_q", "rs3_q")):
            check(f"T{k} return stack[{j}]", int(getattr(core, name)[k].value), g.ret_stack[j])
        check(f"T{k} running", int(core.run_q[k].value), int(golden.running[k]))

    while True:
        await RisingEdge(dut.clk)
        cycle += 1
        dut.ui_in.value = stim.raw_ui_in(cycle)
        dut.uio_in.value = stim.raw_uio_in(cycle)
        if cycle > max_cycles:
            fail(f"exceeded MAX_CYCLES={max_cycles} -- random_threads.py guarantees termination")

        if pending is not None:
            k, word = pending
            pending = None
            d = _decode(word)
            golden = step_thread(golden, k, word, io_read=stim.io_read, abs_cycle=enter_cycle[k])
            commits[k] += 1
            trace.append(f"  T{k} {random_gen.disassemble(word)} (entered EXECUTE at cycle {enter_cycle[k]})")
            skip = d["rd"] if d["opcode"] in (asm.OP_LOAD, asm.OP_LOADX) else None
            check_thread(k, skip)
            check_thread(1 - k)
            s = golden.shared
            check("uo_out", int(dut.uo_out.value), s.uo_out)
            for i in range(8):
                check(f"pin_mode[{i}]", int(pin_ctrl.mode[i].value), s.pin_mode[i])
                check(f"pin_drv[{i}]", int(pin_ctrl.drv[i].value), s.pin_drv[i])
            check("illegal_op_flag", int(core.illegal_op_flag.value), int(s.illegal_op_flag))
            check("call_ret_misuse_flag", int(core.call_ret_misuse_flag.value), int(s.call_ret_misuse_flag))
            if d["opcode"] == asm.OP_STORE:
                check(f"data_mem[{d['imm']}]", int(mem[512 + d["imm"]].value), s.data_mem[d["imm"]])
            if golden.halted:
                check("halted", int(core.halted.value), 1)
                break

        if int(core.halted.value):
            fail("RTL halted but the model has a thread still running")
        if int(core.state.value) == S_EXECUTE:
            k = int(core.cur.value)
            if int(core.entering_execute.value):
                enter_cycle[k] = cycle
            if int(core.exec_commit.value):
                word = int(core.word.value)
                gpc = golden.t[k].pc
                expect = words[gpc] if gpc < len(words) else asm.nop()
                if word != expect:
                    fail(f"T{k} executes {word:#06x} at pc {gpc}, program has {expect:#06x}")
                pending = (k, word)

    for a in range(512):
        check(f"data_mem[{a}] (closing diff)", int(mem[512 + a].value), golden.shared.data_mem[a])
    return commits


@cocotb.test()
async def test_random_threads(dut):
    n_seeds = int(os.environ.get("SEEDS", "25"))
    seed_base = int(os.environ.get("SEED_BASE", "1"))
    max_cycles = int(os.environ.get("MAX_CYCLES", "60000"))
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    total = [0, 0]
    for seed in range(seed_base, seed_base + n_seeds):
        c = await run_one_seed(dut, seed, max_cycles)
        total = [total[0] + c[0], total[1] + c[1]]
        if seed % 10 == 0:
            dut._log.info(f"seed={seed}: thread commits {c}, matched")
    dut._log.info(f"ALL {n_seeds} SEEDS PASSED; commits per thread {total}")
