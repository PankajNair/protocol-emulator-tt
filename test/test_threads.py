# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Directed tests for the two hardware threads (docs/threads.md): THREAD's
TSTART/TSTOP/TID, private registers, shared memory, the scheduler's
alternation, parking a blocked instruction while the other thread runs,
and HALT stopping only one thread. Each test observes uo_out / uio_out,
the same pins firmware would use."""

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import isa_asm as asm
from test import GL, reset_and_boot, run_to_value

PIN2 = 2


async def watch_uo(dut, cycles):
    """(cycle, value) for every uo_out change over `cycles` cycles."""
    seen, last = [], int(dut.uo_out.value)
    for c in range(cycles):
        await RisingEdge(dut.clk)
        v = int(dut.uo_out.value)
        if v != last:
            seen.append((c, v))
            last = v
    return seen


@cocotb.test()
async def test_thread_start_private_registers(dut):
    """TSTART runs thread 1; its R0 is not thread 0's R0, and its HALT
    stops only itself -- thread 0 carries on and outputs its own R0."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.ldi(0, 0x50)),
        (None, lambda L: asm.delay(60, 0)),
        (None, lambda L: asm.out(0)),               # 0x50: thread 1's LDI R0 did not reach it
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.ldi(0, 0xA0)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xA0)
    await run_to_value(dut, 0x50, max_cycles=400)


@cocotb.test()
async def test_thread_alternation(dut):
    """Both ready: one instruction each in turn, so thread 1's OUTs, every
    other instruction of its own, land 12 cycles apart (6 on a single
    thread)."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        ("spin", lambda L: asm.nop()),
        (None, lambda L: asm.jmp(L["spin"])),
        ("t1", lambda L: asm.ldi(1, 0x10)),
        ("lp", lambda L: asm.out(1)),
        (None, lambda L: asm.addi(1, 1)),
        (None, lambda L: asm.jmp(L["lp"])),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x10)
    seen = await watch_uo(dut, 200)
    gaps = {b[0] - a[0] for a, b in zip(seen, seen[1:])}
    assert [v for _, v in seen[:4]] == [0x11, 0x12, 0x13, 0x14], seen
    assert gaps == {18}, f"thread 1's OUT-ADDI-JMP loop at 6 cycles per instruction should repeat every 18 cycles, got {gaps}"


@cocotb.test()
async def test_thread_parked_wait_lets_other_run(dut):
    """Thread 0 parks in an unbounded WAIT; thread 1 keeps counting the
    whole time. When the pin rises, thread 0 finishes its WAIT and runs
    on (0x77, a value thread 1's even count never produces)."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.wait_(PIN2, 1)),
        (None, lambda L: asm.ldi(0, 0x77)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.ldi(2, 0x80)),
        ("lp", lambda L: asm.addi(2, 2)),
        (None, lambda L: asm.out(2)),
        (None, lambda L: asm.jmp(L["lp"])),
    ])
    uio = await reset_and_boot(dut, prog)
    seen = await watch_uo(dut, 300)
    assert len(seen) >= 20, f"thread 1 should keep running while thread 0 waits, saw {len(seen)} outputs"
    assert all(v != 0x77 for _, v in seen)
    dut.uio_in.value = uio | (1 << PIN2)
    await run_to_value(dut, 0x77, max_cycles=60)


@cocotb.test()
async def test_thread_tid_shared_subroutine(dut):
    """One subroutine serves both threads: TID tells them apart."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.delay(80, 0)),
        (None, lambda L: asm.call(L["sub"])),       # thread 0: 0x30
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.call(L["sub"])),       # thread 1: 0x31
        (None, lambda L: asm.halt()),
        ("sub", lambda L: asm.tid()),
        (None, lambda L: asm.beq(L["one"])),
        (None, lambda L: asm.ldi(0, 0x30)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.ret()),
        ("one", lambda L: asm.ldi(0, 0x31)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.ret()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x31)
    await run_to_value(dut, 0x30, max_cycles=400)


@cocotb.test()
async def test_thread_tstop_abandons_parked(dut):
    """TSTOP stops thread 1 while it is parked in a WAIT: when the pin
    later rises, the abandoned WAIT does not finish and nothing after it
    runs (0xEE never appears)."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.delay(40, 0)),
        (None, lambda L: asm.tstop()),
        (None, lambda L: asm.delay(200, 0)),
        (None, lambda L: asm.ldi(0, 0x42)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.wait_(PIN2, 1)),
        (None, lambda L: asm.ldi(0, 0xEE)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    uio = await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 120)
    dut.uio_in.value = uio | (1 << PIN2)
    seen = await watch_uo(dut, 400)
    assert [v for _, v in seen] == [0x42], seen


@cocotb.test()
async def test_thread_restart_keeps_registers(dut):
    """A stopped (HALTed) thread runs again on TSTART, from the new
    address, with its registers as it left them."""
    prog = asm.assemble([
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.delay(60, 0)),
        (None, lambda L: asm.tstart(L["t1"])),
        (None, lambda L: asm.delay(60, 0)),
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.addi(3, 0x21)),
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x21)
    await run_to_value(dut, 0x42, max_cycles=200)


@cocotb.test()
async def test_thread_mailbox_and_load_writeback(dut):
    """Threads talk through data memory: thread 1 stores a byte; thread 0
    polls it with LOAD and uses it at once (the deferred LOAD writeback
    lands in thread 0's register even though thread 1's instruction runs
    in between)."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(1, 0)),
        (None, lambda L: asm.store(1, 7)),          # mailbox empty
        (None, lambda L: asm.tstart(L["t1"])),
        ("poll", lambda L: asm.load(1, 7)),
        (None, lambda L: asm.cmpi(1, 0)),
        (None, lambda L: asm.beq(L["poll"])),
        (None, lambda L: asm.addi(1, 1)),
        (None, lambda L: asm.out(1)),               # 0x5B
        (None, lambda L: asm.halt()),
        ("t1", lambda L: asm.delay(50, 0)),
        (None, lambda L: asm.ldi(1, 0x5A)),
        (None, lambda L: asm.store(1, 7)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x5B, max_cycles=400)


@cocotb.test()
async def test_thread_parked_delay_bound(dut):
    """docs/threads.md timing: between two pin changes n instructions
    apart, a busy other thread adds 3 cycles per instruction (its own
    instruction in between) plus at most 4 for a parked DELAY to be
    resumed (at least 1, its own EXECUTE). SET-high, DELAY 100, SET-low:
    106 cycles alone, so 113-116
    with thread 1 busy (n = 2)."""
    def prog(with_t1):
        return asm.assemble([
            (None, lambda L: asm.tstart(L["t1"]) if with_t1 else asm.nop()),
            (None, lambda L: asm.set_pin(asm.SET_MODE_PUSH_PULL, 0, 1)),
            (None, lambda L: asm.delay(100, 0)),
            (None, lambda L: asm.set_pin(asm.SET_MODE_LEAVE, 0, 0)),
            (None, lambda L: asm.halt()),
            ("t1", lambda L: asm.nop()),
            (None, lambda L: asm.jmp(L["t1"])),
        ])

    async def width(words):
        await reset_and_boot(dut, words)
        n, started = 0, False
        for _ in range(600):
            await RisingEdge(dut.clk)
            hi = int(dut.uio_out.value) & 1 and int(dut.uio_oe.value) & 1
            if hi:
                started = True
                n += 1
            elif started:
                return n
        raise AssertionError("pulse never ended")

    alone = await width(prog(False))
    shared = await width(prog(True))
    dut._log.info(f"pulse {alone} cycles alone, {shared} with thread 1 busy")
    assert alone == 106
    assert alone + 2 * 3 + 1 <= shared <= alone + 2 * 3 + 4


async def parked_srx(dut, rx_thread):
    """A thread parked in SRX while the other is busy receives each byte
    and then the end of the packet (flag 1), whichever thread it is --
    the latched outcome (byte or end) is what its SRX commits
    (docs/threads.md rules 4-5). CAN-style receive on pin 1, as in
    test_ser.py's test_ser_rx_can_style_and_overrun."""
    from test_ser import HANDSHAKE, boot as ser_boot, cfg_asm
    from test_can import stuff as can_stuff
    cfg = {0: 20, 1: 0, 2: 10, 3: 0, 5: (14 << 4) | 5, 6: 0x99, 7: 0x45, 8: 0x00,
           4: 0b1001_1000}
    if True:
        rx = """
rx:     SRX  R0
        BEQ  rxend
        CALL putb
        JMP  rx
rxend:  LDI  R0, 0xEE
        CALL putb
        HALT
"""
        busy = """
busy:   ADDI R1, 1
        JMP  busy
"""
        main = cfg_asm(cfg) + "\n        TSTART t1\n"
        if rx_thread == 0:
            src = main + rx + "t1:\n" + busy + HANDSHAKE
        else:
            src = main + busy + "t1:\n" + rx + HANDSHAKE
        bus = await ser_boot(dut, src, idle=(1, 1))
        data = [0x00, 0xA5]
        line = can_stuff([(b >> i) & 1 for b in data for i in range(8)])
        await ClockCycles(dut.clk, 200)
        cocotb.start_soon(bus.drive_levels(line + [1] * 10, 20, pin=1))
        got = [await bus.recv() for _ in range(3)]
        assert got == data + [0xEE], f"thread {rx_thread} received {[hex(x) for x in got]}"
        await ClockCycles(dut.clk, 30)           # its RET and HALT
        if not GL:
            core = dut.user_project.u_core
            assert int(core.run_q[rx_thread].value) == 0 and int(core.run_q[1 - rx_thread].value) == 1


@cocotb.test()
async def test_thread0_parked_srx_byte_and_end(dut):
    await parked_srx(dut, 0)


@cocotb.test()
async def test_thread1_parked_srx_byte_and_end(dut):
    await parked_srx(dut, 1)


@cocotb.test()
async def test_thread1_stack_high_addresses(dut):
    """Thread 1's return stack holds full 9-bit addresses: a 4-deep chain
    called by thread 1 from words 390+, then one from low words, while
    thread 0 spins."""
    def chain(tag, out_v):
        return [
            (f"{tag}0", lambda L: asm.call(L[f"{tag}1"])),
            (None, lambda L, v=out_v: asm.ldi(0, v)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
            (f"{tag}1", lambda L: asm.call(L[f"{tag}2"])),
            (None, lambda L: asm.ret()),
            (f"{tag}2", lambda L: asm.call(L[f"{tag}3"])),
            (None, lambda L: asm.ret()),
            (f"{tag}3", lambda L, v=out_v + 1: asm.ldi(0, v)),
            (None, lambda L: asm.out(0)),
            (None, lambda L: asm.ret()),
        ]
    low = asm.assemble([
        (None, lambda L: asm.tstart(390)),
        ("spin", lambda L: asm.jmp(L["spin"])),
        ("lo", lambda L: asm.call(L["l0"])),
        (None, lambda L: asm.halt()),
    ] + chain("l", 0xD0))
    high = asm.assemble([
        (None, lambda L: asm.call(L["h0"])),
        (None, lambda L: asm.jmp(2)),               # thread 1 back to page 0: "lo"
    ] + chain("h", 0xE0), origin=390)
    prog = low + [asm.nop()] * (390 - len(low)) + high
    await reset_and_boot(dut, prog)
    for v in (0xE1, 0xE0, 0xD1, 0xD0):
        await run_to_value(dut, v, max_cycles=600)
