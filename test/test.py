# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

import isa_asm as asm

# uio bit positions -- pin_index doubles as the uio bit position
# throughout this design (docs/architecture.md Pin map).
HOST_GO_BIT = 4
HOST_STATUS_BIT = 5
START_BIT = 6

# Gate-level simulation (`GATES=yes make`, run by the TinyTapeout GDS
# action on the hardened netlist): internal RTL signals (u_core.*) don't
# exist in the flattened netlist. Tests that only observe internal state
# are skipped there; tests with a behavioral part keep it and drop only
# the internal probes.
GL = os.environ.get("GATES") == "yes"


def _bit(value: int, n: int) -> int:
    return (value >> n) & 1


def host_status(dut) -> int:
    """HOST_STATUS as the host physically sees it: the chip must be
    driving uio[5] (uio_oe[5]=1) for its value to mean anything. Reading
    uio_out alone let a stuck-at-0 uio_oe[5] -- the chip unable to talk
    to the host at all -- pass every test."""
    assert _bit(int(dut.uio_oe.value), HOST_STATUS_BIT) == 1, "HOST_STATUS (uio[5]) not driven: uio_oe[5]=0"
    return _bit(int(dut.uio_out.value), HOST_STATUS_BIT)


async def wait_host_status(dut, level: int, max_cycles: int = 200, what: str = ""):
    """Bounded wait for HOST_STATUS == level. An unbounded loop here hung
    the whole suite (and make mutate) on a boot-handshake bug instead of
    failing it."""
    for _ in range(max_cycles):
        if host_status(dut) == level:
            return
        await RisingEdge(dut.clk)
    assert False, f"HOST_STATUS never reached {level} within {max_cycles} cycles {what}".rstrip()


async def load_byte(dut, byte_val, uio_in_state, expect_echo=None):
    """One LOAD-mode boot write: host asserts HOST_GO, waits for the
    HOST_STATUS ack, then releases and waits for the ack to clear
    (docs/architecture.md Pipeline LOAD section's write-commit
    handshake) -- not a fixed cycle count, just level transitions.
    The ack must also HOLD until the host drops HOST_GO: the host is
    entitled to sample it late (architecture.md), so an ack that
    withdraws early is a protocol violation, checked here.

    `expect_echo`: the uo_out address echo the spec says is "now
    guaranteed valid" the moment the ack rises (architecture.md LOAD
    section) -- checked right there, not after the handshake. An echo
    that lagged the ack by one pulse passed every gate until the
    red-team agent found it (docs/VAL.md section 17)."""
    dut.ui_in.value = byte_val
    uio_in_state |= 1 << HOST_GO_BIT
    dut.uio_in.value = uio_in_state

    await wait_host_status(dut, 1, what="(boot write ack)")
    if expect_echo is not None:
        echo = int(dut.uo_out.value)
        assert echo == expect_echo, f"boot echo {echo:#x} at the ack, spec says {expect_echo:#x}"
    for _ in range(4):  # host deliberately slow to react; ack must persist
        await RisingEdge(dut.clk)
        assert host_status(dut) == 1, "boot write ack dropped while HOST_GO still high"

    uio_in_state &= ~(1 << HOST_GO_BIT)
    dut.uio_in.value = uio_in_state

    await wait_host_status(dut, 0, what="(boot ack clear)")
    return uio_in_state


_clock_task = None


def _ensure_clock(dut):
    """One clock per test. Some tests call reset_and_boot twice; starting
    a second Clock on the same signal is the same leak fixed in
    test_random.py (0636edf). cocotb cancels tasks at test end, so a
    finished task means a new test."""
    global _clock_task
    if _clock_task is None or _clock_task.done():
        _clock_task = cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())  # 50MHz, info.yaml clock_hz


async def reset_and_boot(dut, words, ui_in_for_run=None):
    """Starts the clock, resets the DUT, streams `words` in via the
    LOAD-mode boot handshake, then pulses START (uio[6]). Returns the
    uio_in state after START is released (HOST_GO/START both low) so
    callers that need to keep driving other uio bits (WAIT/INB tests)
    continue from the right base instead of reconstructing it.

    ui_in is overwritten byte-by-byte by the LOAD-mode boot stream
    itself (load_byte sets it per boot byte) -- `ui_in_for_run`, if
    given, is applied AFTER the boot stream but BEFORE pulsing START,
    not after this function returns: START's synchronized rising edge
    (and the very first instruction after it) can land only ~2 cycles
    into the START-hold window this function does internally, so a
    caller setting ui_in only after this returns can race a program
    whose first instruction is IN -- confirmed the hard way, an earlier
    version of test_in raced exactly this and read a stale boot-stream
    leftover byte instead."""
    _ensure_clock(dut)

    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)

    uio_in_state = 0
    for k, b in enumerate(asm.to_bytes(words), start=1):
        # echo = post-increment counter's low 8 bits (images < 1024 bytes)
        uio_in_state = await load_byte(dut, b, uio_in_state, expect_echo=k & 0xFF)

    if ui_in_for_run is not None:
        dut.ui_in.value = ui_in_for_run

    uio_in_state |= 1 << START_BIT
    dut.uio_in.value = uio_in_state
    await ClockCycles(dut.clk, 4)
    uio_in_state &= ~(1 << START_BIT)
    dut.uio_in.value = uio_in_state
    return uio_in_state


async def run_to_value(dut, target_value, max_cycles=300):
    """Clocks the DUT until uo_out == target_value, returning the cycle
    count at which it first does. A real hang/bug shows up as an
    assertion failure here, not infinite patience -- target_value must
    never be uo_out's reset value (0) for this to be a meaningful
    check; every test below picks a nonzero, distinct marker."""
    assert target_value != 0, "target_value must be nonzero (0 is uo_out's reset value)"
    for c in range(1, max_cycles + 1):
        await RisingEdge(dut.clk)
        if int(dut.uo_out.value) == target_value:
            return c
    assert False, f"uo_out never reached {target_value:#x} within {max_cycles} cycles"


@cocotb.test()
async def test_boot_load_execute_halt(dut):
    """Streams LDI R0,42 / OUT R0 / HALT in via the LOAD-mode boot
    handshake, pulses START, and checks the CPU actually runs it end to
    end: uo_out should reach 42 and then freeze there (HALT is
    documented as resumable only by external reset)."""
    prog = [asm.ldi(0, 42), asm.out(0), asm.halt()]
    await reset_and_boot(dut, prog)

    await run_to_value(dut, 42, max_cycles=60)
    dut._log.info("uo_out == 42, LDI/OUT ran correctly")

    await ClockCycles(dut.clk, 20)
    assert dut.uo_out.value == 42, "uo_out drifted after HALT -- FSM should be frozen"
    dut._log.info("uo_out held steady post-HALT, FSM frozen as expected")


@cocotb.test()
async def test_branch_taken(dut):
    """JMP, and BEQ/BNE when their condition IS met, all actually jump
    -- each poison instruction below is only reachable if the branch
    right before it failed to take."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 1)),
        (None, lambda L: asm.jmp(L["after_jmp"])),
        (None, lambda L: asm.out(0)),          # poison: JMP didn't take
        (None, lambda L: asm.halt()),          # poison path halts early
        ("after_jmp", lambda L: asm.ldi(0, 5)),
        (None, lambda L: asm.ldi(1, 5)),
        (None, lambda L: asm.cmp_(0, 1)),      # flag = (5==5) = 1
        (None, lambda L: asm.beq(L["after_beq"])),
        (None, lambda L: asm.ldi(2, 0xAA)),    # poison: BEQ didn't take
        (None, lambda L: asm.halt()),
        ("after_beq", lambda L: asm.ldi(2, 0x11)),
        (None, lambda L: asm.ldi(1, 6)),
        (None, lambda L: asm.cmp_(0, 1)),      # flag = (5==6) = 0
        (None, lambda L: asm.bne(L["after_bne"])),
        (None, lambda L: asm.ldi(2, 0xBB)),    # poison: BNE didn't take
        (None, lambda L: asm.halt()),
        ("after_bne", lambda L: asm.out(2)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x11)
    dut._log.info("JMP, BEQ-taken, and BNE-taken all correct")


@cocotb.test()
async def test_branch_not_taken(dut):
    """BEQ/BNE do NOT jump when their condition is false -- each poison
    instruction is only reachable if the branch incorrectly took."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 5)),
        (None, lambda L: asm.ldi(1, 6)),
        (None, lambda L: asm.cmp_(0, 1)),      # flag = (5==6) = 0
        (None, lambda L: asm.beq(L["poison1"])),  # needs flag=1 -- must NOT take
        (None, lambda L: asm.ldi(1, 5)),
        (None, lambda L: asm.cmp_(0, 1)),      # flag = (5==5) = 1
        (None, lambda L: asm.bne(L["poison1"])),  # needs flag=0 -- must NOT take
        (None, lambda L: asm.ldi(2, 0x33)),
        (None, lambda L: asm.jmp(L["done"])),
        ("poison1", lambda L: asm.ldi(2, 0x77)),
        (None, lambda L: asm.halt()),
        ("done", lambda L: asm.out(2)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x33)
    dut._log.info("BEQ-not-taken and BNE-not-taken both correct")


@cocotb.test()
async def test_call_ret(dut):
    """CALL pushes the correct return address (the word right after the
    CALL itself), RET returns to it."""
    prog = asm.assemble([
        (None, lambda L: asm.call(L["sub"])),
        (None, lambda L: asm.out(0)),          # return lands here
        (None, lambda L: asm.halt()),
        ("sub", lambda L: asm.ldi(0, 0x42)),
        (None, lambda L: asm.ret()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x42)
    dut._log.info("CALL/RET round-trip correct")


@cocotb.test()
async def test_loop(dut):
    """LOOP actually repeats the right number of times -- measured
    differentially (count=3 vs count=1) rather than against a hand-
    derived absolute cycle count, so this test can't be wrong about the
    same kind of off-by-one it's trying to catch in the DUT."""

    def build(count):
        return asm.assemble([
            (None, lambda L: asm.ldi(0, count)),
            ("loop", lambda L: asm.ldi(1, 0xAA)),  # loop-body marker
            (None, lambda L: asm.loop_(L["loop"], 0)),
            (None, lambda L: asm.out(1)),
            (None, lambda L: asm.halt()),
        ])

    await reset_and_boot(dut, build(1))
    cycles_1 = await run_to_value(dut, 0xAA)

    await reset_and_boot(dut, build(3))
    cycles_3 = await run_to_value(dut, 0xAA)

    extra = cycles_3 - cycles_1
    dut._log.info(f"count=1: {cycles_1} cycles, count=3: {cycles_3} cycles, extra={extra}")
    # 2 extra passes through the loop body (LDI + LOOP, 3 cycles each).
    assert extra == 12, f"expected 2 extra passes (12 cycles), got {extra}"


@cocotb.test()
async def test_delay_timing(dut):
    """DELAY adds exactly N extra cycles -- measured differentially
    (mantissa=6 vs mantissa=0) against the same OUT-to-OUT gap, so this
    test verifies the *added* delay without needing to independently
    derive the absolute baseline gap by hand."""

    def build(mantissa):
        return [
            asm.ldi(0, 0x11),
            asm.out(0),
            asm.delay(mantissa, 0),
            asm.ldi(0, 0x22),
            asm.out(0),
            asm.halt(),
        ]

    async def measure(mantissa):
        await reset_and_boot(dut, build(mantissa))
        t1 = await run_to_value(dut, 0x11)
        # run_to_value clocks from 0, so re-measure the gap to 0x22 from here.
        for c in range(1, 300):
            await RisingEdge(dut.clk)
            if int(dut.uo_out.value) == 0x22:
                return c
        assert False, "uo_out never reached 0x22"

    gap0 = await measure(0)
    gap6 = await measure(6)
    dut._log.info(f"mantissa=0 gap={gap0}, mantissa=6 gap={gap6}")
    assert gap6 - gap0 == 6, f"expected exactly 6 extra cycles, got {gap6 - gap0}"


@cocotb.test()
async def test_wait_condition_met(dut):
    """WAIT genuinely blocks until its pin condition is met, not just
    coincidentally fast -- confirmed both ways: no output for a healthy
    margin before HOST_GO is asserted, and a prompt one after."""
    prog = [
        asm.wait_(HOST_GO_BIT, 1),  # unbounded: block until HOST_GO==1
        asm.ldi(0, 0x55),
        asm.out(0),
        asm.halt(),
    ]
    uio_in_state = await reset_and_boot(dut, prog)

    await ClockCycles(dut.clk, 50)
    assert int(dut.uo_out.value) == 0, "uo_out changed before HOST_GO was ever asserted -- WAIT didn't block"

    uio_in_state |= 1 << HOST_GO_BIT
    dut.uio_in.value = uio_in_state
    cycles = await run_to_value(dut, 0x55, max_cycles=50)
    dut._log.info(f"WAIT unblocked {cycles} cycles after HOST_GO asserted")


@cocotb.test()
async def test_wait_timeout(dut):
    """WAIT with a bounded timeout on a pin that's never driven times
    out and sets the shared flag -- observed via a following BEQ, since
    the flag has no direct port."""
    prog = asm.assemble([
        (None, lambda L: asm.wait_(0, 1, mantissa=5, exponent=0)),  # pin_index=0 never driven high
        (None, lambda L: asm.beq(L["timed_out"])),  # flag=1 (timeout) -> should take
        (None, lambda L: asm.ldi(0, 0xAA)),          # poison: condition wrongly seen as met
        (None, lambda L: asm.halt()),
        ("timed_out", lambda L: asm.ldi(0, 0xCC)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xCC)
    dut._log.info("WAIT timeout correctly set the flag, BEQ consumed it")


@cocotb.test()
async def test_set_outb_pin_drive(dut):
    """SET configures a protocol pin push-pull and drives an initial
    value; OUTB then drives it from a register bit."""
    prog = [
        asm.ldi(0, 0x81),  # 0b10000001 -- bit0=1, bit7=1
        asm.set_pin(asm.SET_MODE_PUSH_PULL, pin_index=0, value=0),
        asm.outb(0, pin_index=0, bitsel=asm.BITSEL_BIT0),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 40)

    uio_oe = int(dut.uio_oe.value)
    uio_out = int(dut.uio_out.value)
    assert _bit(uio_oe, 0) == 1, "pin_index=0 should be driven (push-pull) after SET"
    assert _bit(uio_out, 0) == 1, "OUTB should have driven bit0 of R0 (=1) onto the pin"


@cocotb.test()
async def test_open_drain_release(dut):
    """SET open-drain + value=1 (release) leaves the pin Hi-Z -- an
    external pull-up, not this chip, would pull it high."""
    prog = [
        asm.set_pin(asm.SET_MODE_OPEN_DRAIN, pin_index=1, value=1),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 40)
    assert _bit(int(dut.uio_oe.value), 1) == 0, "open-drain release should leave oe=0 (Hi-Z)"


@cocotb.test()
async def test_open_drain_drive_low(dut):
    """SET open-drain + value=0 actively drives the pin low."""
    prog = [
        asm.set_pin(asm.SET_MODE_OPEN_DRAIN, pin_index=1, value=0),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 40)
    assert _bit(int(dut.uio_oe.value), 1) == 1, "open-drain drive-low should assert oe"
    assert _bit(int(dut.uio_out.value), 1) == 0, "open-drain drive-low should output 0"


@cocotb.test()
async def test_inb_reads_pin(dut):
    """INB captures an externally-driven protocol pin's synchronized
    level into a register bit; OUT then reveals it."""
    prog = [
        asm.ldi(0, 0),
        asm.inb(0, pin_index=1, bitsel=asm.BITSEL_BIT0),
        asm.out(0),
        asm.halt(),
    ]
    uio_in_state = 1 << 1  # drive uio[1] high before/through the whole run
    await reset_and_boot(dut, prog)
    dut.uio_in.value = int(dut.uio_in.value) | uio_in_state
    await run_to_value(dut, 0x01)
    dut._log.info("INB correctly captured the externally-driven pin")


@cocotb.test()
async def test_store_load(dut):
    """STORE writes the data region; a LOAD from the same address on
    the VERY NEXT instruction already sees the fresh value -- the
    documented hazard-free trailing-writeback case
    (docs/architecture.md Pipeline FETCH_LO/FETCH_HI/EXECUTE section)."""
    prog = [
        asm.ldi(0, 0x77),
        asm.store(0, 0),
        asm.load(1, 0),
        asm.out(1),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x77)
    dut._log.info("STORE/LOAD round-trip correct, including same-cycle-adjacent hazard")


@cocotb.test()
async def test_loadx(dut):
    """LOADX indexes the data region by a register's value."""
    prog = [
        asm.ldi(0, 5),
        asm.store(0, 3),   # mem[512+3] = 5
        asm.ldi(2, 3),     # index register
        asm.loadx(1, 2),   # R1 <= mem[512 + R2] = mem[515] = 5
        asm.out(1),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 5)
    dut._log.info("LOADX register-indexed addressing correct")


@cocotb.test()
async def test_xor(dut):
    """XOR Rd, Rs writes Rd ^ Rs and leaves the flag alone (docs/isa.md
    XOR row): a set flag survives an XOR, so BEQ after it still branches.
    XOR with itself clears a register."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 0xA5)),
        (None, lambda L: asm.ldi(1, 0x3C)),
        (None, lambda L: asm.cmp_(0, 0)),           # flag = 1
        (None, lambda L: asm.xor_(0, 1)),           # R0 = 0x99, flag stays 1
        (None, lambda L: asm.beq(L["ok"])),
        (None, lambda L: asm.halt()),
        ("ok", lambda L: asm.out(0)),               # 0x99
        (None, lambda L: asm.xor_(1, 1)),           # R1 = 0
        (None, lambda L: asm.ldi(2, 0x42)),
        (None, lambda L: asm.add(2, 1)),            # 0x42 + 0 = 0x42: R1 really is 0
        (None, lambda L: asm.out(2)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x99)
    await run_to_value(dut, 0x42)
    dut._log.info("XOR result and flag preservation correct")


@cocotb.test()
async def test_add_carry(dut):
    """ADD Rd, Rs writes (Rd + Rs) mod 256 and sets the flag to the carry
    out: 0xF0 + 0x20 = 0x10 carry 1 (BEQ taken), then 0x10 + 0x20 = 0x30
    carry 0 (BNE taken)."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 0xF0)),
        (None, lambda L: asm.ldi(1, 0x20)),
        (None, lambda L: asm.add(0, 1)),            # 0x10, carry
        (None, lambda L: asm.beq(L["c1"])),
        (None, lambda L: asm.halt()),
        ("c1", lambda L: asm.out(0)),               # 0x10
        (None, lambda L: asm.add(0, 1)),            # 0x30, no carry
        (None, lambda L: asm.bne(L["c0"])),
        (None, lambda L: asm.halt()),
        ("c0", lambda L: asm.out(0)),               # 0x30
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x10)
    await run_to_value(dut, 0x30)
    dut._log.info("ADD result and carry flag correct")


@cocotb.test()
async def test_rr_and_or_mov(dut):
    """AND, OR and MOV (RR functions 0, 1, 3) write Rd and leave the flag
    alone (docs/isa.md RR row): a set flag survives all three."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 0xCA)),
        (None, lambda L: asm.ldi(1, 0x5F)),
        (None, lambda L: asm.cmp_(0, 0)),           # flag = 1
        (None, lambda L: asm.mov(2, 0)),            # R2 = 0xCA
        (None, lambda L: asm.and_(2, 1)),           # R2 = 0x4A
        (None, lambda L: asm.out(2)),
        (None, lambda L: asm.mov(3, 0)),
        (None, lambda L: asm.or_(3, 1)),            # R3 = 0xDF
        (None, lambda L: asm.beq(L["ok"])),
        (None, lambda L: asm.halt()),
        ("ok", lambda L: asm.out(3)),
        (None, lambda L: asm.mov(0, 1)),            # R0 = 0x5F, R1 unchanged
        (None, lambda L: asm.add(0, 1)),            # 0xBE
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x4A)
    await run_to_value(dut, 0xDF)
    await run_to_value(dut, 0xBE)
    dut._log.info("AND/OR/MOV results and flag preservation correct")


@cocotb.test()
async def test_rr_sub_borrow(dut):
    """SUB Rd, Rs writes (Rd - Rs) mod 256 and sets the flag to the
    borrow (Rs > Rd): 0x10 - 0x20 = 0xF0 borrow 1, 0x30 - 0x30 = 0 borrow
    0, 0x30 - 0x10 = 0x20 borrow 0."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 0x10)),
        (None, lambda L: asm.ldi(1, 0x20)),
        (None, lambda L: asm.sub(0, 1)),            # 0xF0, borrow
        (None, lambda L: asm.beq(L["b1"])),
        (None, lambda L: asm.halt()),
        ("b1", lambda L: asm.out(0)),
        (None, lambda L: asm.ldi(0, 0x30)),
        (None, lambda L: asm.ldi(2, 0x30)),
        (None, lambda L: asm.sub(0, 2)),            # 0, no borrow (equal)
        (None, lambda L: asm.bne(L["b0"])),
        (None, lambda L: asm.halt()),
        ("b0", lambda L: asm.ldi(0, 0x30)),
        (None, lambda L: asm.ldi(3, 0x10)),
        (None, lambda L: asm.sub(0, 3)),            # 0x20, no borrow
        (None, lambda L: asm.bne(L["b2"])),
        (None, lambda L: asm.halt()),
        ("b2", lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xF0)
    await run_to_value(dut, 0x20)
    dut._log.info("SUB result and borrow flag correct")


@cocotb.test()
async def test_alu_immediates(dut):
    """ANDI, ORI, XORI leave the flag alone; ADDI sets it to the carry
    out (docs/isa.md ALUI/ALUI2 rows)."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(1, 0xB7)),
        (None, lambda L: asm.cmp_(1, 1)),           # flag = 1
        (None, lambda L: asm.andi(1, 0x3C)),        # 0x34
        (None, lambda L: asm.ori(1, 0x81)),         # 0xB5
        (None, lambda L: asm.xori(1, 0xFF)),        # 0x4A
        (None, lambda L: asm.beq(L["kept"])),
        (None, lambda L: asm.halt()),
        ("kept", lambda L: asm.out(1)),
        (None, lambda L: asm.addi(1, 0xC0)),        # 0x0A, carry
        (None, lambda L: asm.beq(L["c1"])),
        (None, lambda L: asm.halt()),
        ("c1", lambda L: asm.out(1)),
        (None, lambda L: asm.addi(1, 0x05)),        # 0x0F, no carry
        (None, lambda L: asm.bne(L["c0"])),
        (None, lambda L: asm.halt()),
        ("c0", lambda L: asm.out(1)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x4A)
    await run_to_value(dut, 0x0A)
    await run_to_value(dut, 0x0F)
    dut._log.info("ANDI/ORI/XORI/ADDI results and flags correct")


@cocotb.test()
async def test_cmpi(dut):
    """CMPI sets flag = (Rd == imm8), CMPLTI flag = (Rd < imm8) unsigned;
    neither writes Rd. Both polarities of each, and the CMPLTI boundary
    (Rd == imm8 is not less than)."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(2, 0x80)),
        (None, lambda L: asm.cmpi(2, 0x80)),
        (None, lambda L: asm.bne(L["bad"])),        # equal: flag 1
        (None, lambda L: asm.cmpi(2, 0x81)),
        (None, lambda L: asm.beq(L["bad"])),        # not equal: flag 0
        (None, lambda L: asm.cmplti(2, 0x81)),
        (None, lambda L: asm.bne(L["bad"])),        # 0x80 < 0x81: flag 1
        (None, lambda L: asm.cmplti(2, 0x80)),
        (None, lambda L: asm.beq(L["bad"])),        # 0x80 < 0x80 false
        (None, lambda L: asm.cmplti(2, 0x7F)),
        (None, lambda L: asm.beq(L["bad"])),        # unsigned: 0x80 > 0x7F
        (None, lambda L: asm.out(2)),               # Rd untouched: 0x80
        (None, lambda L: asm.halt()),
        ("bad", lambda L: asm.ldi(0, 0xEE)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x80)
    dut._log.info("CMPI/CMPLTI flags correct, Rd untouched")


@cocotb.test()
async def test_storex(dut):
    """STOREX Rd, Rs writes Rd to data offset Rs (byte 512 + Rs); LOAD and
    LOADX read it back. Fills offsets 40..43 in a loop with an index
    register, which STORE's fixed address could not do."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(3, 0)),
        (None, lambda L: asm.store(3, 44)),         # the byte past the run, cleared
        (None, lambda L: asm.ldi(1, 40)),           # index
        (None, lambda L: asm.ldi(0, 0x61)),         # value
        (None, lambda L: asm.ldi(2, 4)),            # count
        ("lp", lambda L: asm.storex(0, 1)),
        (None, lambda L: asm.addi(1, 1)),
        (None, lambda L: asm.addi(0, 1)),
        (None, lambda L: asm.loop_(L["lp"], 2)),
        (None, lambda L: asm.load(3, 42)),          # 0x63
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.ldi(1, 43)),
        (None, lambda L: asm.loadx(3, 1)),          # 0x64
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.load(3, 44)),          # still 0
        (None, lambda L: asm.addi(3, 0x70)),
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x63)
    await run_to_value(dut, 0x64)
    await run_to_value(dut, 0x70)
    dut._log.info("STOREX wrote the indexed bytes and nothing past them")


@cocotb.test()
async def test_jr_jump_table(dut):
    """JR Rs jumps to word page*256 + Rs (docs/isa.md RR row): a jump
    table dispatched on a computed index, then a JR into page 1 (words
    256-511) and back."""
    entries = [
        (None, lambda L: asm.ldi(1, L["t0"] + 2)),  # computed target: third table slot
        (None, lambda L: asm.jr(1)),
        (None, lambda L: asm.halt()),
        ("t0", lambda L: asm.halt()),
        (None, lambda L: asm.halt()),
        (None, lambda L: asm.ldi(0, 0xC2)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.ldi(1, 300 - 256)),
        (None, lambda L: asm.jr(1, 1)),             # to word 300
        (None, lambda L: asm.halt()),
        ("back", lambda L: asm.ldi(0, 0xC4)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ]
    prog = asm.assemble(entries)
    labels = {"back": 10}
    prog += [asm.nop()] * (300 - len(prog))
    prog += [asm.ldi(0, 0xC3), asm.out(0), asm.ldi(1, labels["back"]), asm.jr(1, 0)]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xC2)
    await run_to_value(dut, 0xC3)
    await run_to_value(dut, 0xC4)
    dut._log.info("JR jump table and page 1 round trip correct")


@cocotb.test()
async def test_shift(dut):
    """SHIFT left and right both work, in that order (both directions
    verified via the sequence they appear on uo_out, not just the
    final value)."""
    prog = [
        asm.ldi(0, 0b00000011),
        asm.shift(0, asm.SHIFT_LEFT),
        asm.out(0),                      # expect 6
        asm.ldi(1, 0b10000000),
        asm.shift(1, asm.SHIFT_RIGHT),
        asm.out(1),                      # expect 64
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 6)
    await run_to_value(dut, 64)
    dut._log.info("SHIFT left then right both correct, in order")


@cocotb.test()
async def test_shift_vacated_bit_is_zero(dut):
    """isa.md SHIFT row: the vacated bit is always 0 (no rotate). The
    values in test_shift shift out a 0, so a rotate would pass there;
    0x81 shifts out a 1 in both directions."""
    prog = [
        asm.ldi(0, 0x81),
        asm.shift(0, asm.SHIFT_RIGHT),
        asm.out(0),                      # expect 0x40, a rotate gives 0xC0
        asm.ldi(1, 0x81),
        asm.shift(1, asm.SHIFT_LEFT),
        asm.out(1),                      # expect 0x02, a rotate gives 0x03
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x40)
    await run_to_value(dut, 0x02)
    dut._log.info("SHIFT fills the vacated bit with 0 in both directions")


@cocotb.test()
async def test_delay_exp3_full_counter_width(dut):
    """DELAY at its largest reach: 511 << 15 = 16,744,448 cycles (isa.md
    DELAY row, "exponent=3 -> up to ~16.7M"). Until this test nothing
    used an exponent-3 mantissa above 1, so a counter sized for WAIT's
    smaller reach (20 bits) passed every gate -- found by the red-team
    agent (docs/VAL.md section 17).
    Two checks: the counter's first value after load is exactly N-1
    (a one-cycle, width-independent check of the whole 24-bit range;
    RTL only), and the DELAY hasn't ended 100k cycles in (pins only, so
    it also runs on the gate-level netlist)."""
    n = 511 << 15
    prog = [asm.ldi(0, 0x11), asm.out(0), asm.delay(511, 3), asm.ldi(0, 0x22), asm.out(0), asm.halt()]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x11, max_cycles=60)
    if not GL:
        cnt = dut.user_project.u_core.u_cycle_counter.count
        for _ in range(20):
            await RisingEdge(dut.clk)
            if int(cnt.value) != 0:
                break
        assert int(cnt.value) == n - 1, f"counter loaded {int(cnt.value)}, expected {n - 1}"
    for _ in range(10):
        await ClockCycles(dut.clk, 10_000)
        assert int(dut.uo_out.value) == 0x11, f"DELAY of {n} cycles ended within 100,000 cycles"


@cocotb.test()
async def test_wait_timeout_exp3_even_mantissa(dut):
    """WAIT with exponent 3 and an even mantissa times out after exactly
    mantissa << 15 cycles (isa.md WAIT row: only a computed timeout of 0
    is unbounded). 2 << 15 = 65,536 has its low 16 bits all 0, so a
    timeout check computed in 16 bits made this WAIT unbounded and
    passed every gate (red-team rt03, docs/VAL.md section 17); the only
    expiring wide WAIT anywhere was the board's 1 << 15."""
    prog = asm.assemble([
        (None, lambda L: asm.wait_(0, 1, mantissa=2, exponent=3)),  # pin 0 never driven high
        (None, lambda L: asm.beq(L["timed_out"])),
        (None, lambda L: asm.ldi(0, 0xAA)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
        ("timed_out", lambda L: asm.ldi(0, 0xCC)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    c = await run_to_value(dut, 0xCC, max_cycles=70_000)
    assert 2 << 15 <= c <= (2 << 15) + 40, f"WAIT 2<<15 timed out after {c} cycles"


@cocotb.test(skip=GL)  # deposits into the counter register
async def test_delay_counter_expires_only_at_zero(dut):
    """The counter must expire only when it reaches 0, whatever bit is
    set. A comparator on count[19:0] passed every gate (red-team rt04):
    a long DELAY only exits early once the low bits roll to 0, ~1M cycles
    in. Instead of waiting for that, set the counter to each
    power-of-two from bit 8 to bit 23 (low bits all 0; small values would
    legitimately reach 0 within the check) in the middle of
    a long DELAY and check the DELAY is still running, so a narrow
    compare of any width fails within a cycle."""
    prog = [asm.ldi(0, 0x11), asm.out(0), asm.delay(511, 3), asm.ldi(0, 0x22), asm.out(0), asm.halt()]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x11, max_cycles=60)
    cnt = dut.user_project.u_core.u_cycle_counter.count
    for _ in range(20):
        await RisingEdge(dut.clk)
        if int(cnt.value) != 0:
            break
    for b in range(8, 24):
        await RisingEdge(dut.clk)
        cnt.value = 1 << b
        for _ in range(3):
            await RisingEdge(dut.clk)
        assert int(dut.uo_out.value) == 0x11, f"DELAY ended early with count = 1 << {b}"
        # still counting down from the deposited value (the write lands
        # within a cycle, so allow a small window)
        assert (1 << b) - 4 <= int(cnt.value) < (1 << b), f"count after 1 << {b}: {int(cnt.value)}"


@cocotb.test(skip=GL)  # reads the synchronizer flops directly
async def test_sync_depth_matches_harness_sync_delay(dut):
    """Pins io_stimulus.SYNC_DELAY to the RTL's synchronizer depth.

    SYNC_DELAY (3) is measured, not derived: 2 flops (docs/architecture.md
    Pin map) plus 1 cycle from how cocotb lands a write made right after
    RisingEdge. Calibrated alone, it would silently follow a change that
    altered BOTH synchronizer paths. Here each lag is measured with the
    harness's own pattern (drive right after RisingEdge, read right after
    each later RisingEdge), and the raw port's own lag is measured the
    same way, so the difference is the flop depth with the cocotb
    offset cancelled out:
      lag(sync) - lag(port) == 2   (absolute depth, both ui and uio)
      lag(sync) == SYNC_DELAY      (the harness constant matches it)
    The formal props in formal/agent_pin_ctrl_sync_depth_props.v prove
    the same depth for every consumer, pin_read included."""
    from io_stimulus import SYNC_DELAY

    _ensure_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    pc = dut.user_project.u_pin_ctrl

    async def lag(drive, read, value):
        await RisingEdge(dut.clk)
        drive(value)
        for k in range(10):
            if k and int(read()) == value:
                return k
            await RisingEdge(dut.clk)
        assert False, f"{value:#x} never appeared"

    def set_ui(v):
        dut.ui_in.value = v

    def set_uio(v):
        dut.uio_in.value = v

    # uio values keep bits 4 (HOST_GO) and 6 (START) low
    port_ui = await lag(set_ui, lambda: dut.ui_in.value, 0xA5)
    sync_ui = await lag(set_ui, lambda: pc.ui_in_ff2.value, 0x5A)
    port_uio = await lag(set_uio, lambda: dut.uio_in.value, 0xA5)
    sync_uio = await lag(set_uio, lambda: pc.uio_in_ff2.value, 0x8A)
    dut._log.info(f"lags: ui port={port_ui} sync={sync_ui}; uio port={port_uio} sync={sync_uio}; "
                  f"SYNC_DELAY={SYNC_DELAY}")
    assert sync_ui - port_ui == 2, f"ui_in synchronizer depth {sync_ui - port_ui}, spec says 2"
    assert sync_uio - port_uio == 2, f"uio_in synchronizer depth {sync_uio - port_uio}, spec says 2"
    assert sync_ui == sync_uio == SYNC_DELAY, (
        f"io_stimulus.SYNC_DELAY={SYNC_DELAY} but measured lag ui={sync_ui} uio={sync_uio}")


@cocotb.test()
async def test_testbit(dut):
    """TEST-bit reads a register bit into the shared flag; a following
    BEQ consumes it."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 0b00000100)),  # bit2=1
        (None, lambda L: asm.testbit(0, 2)),        # flag <= R0[2] = 1
        (None, lambda L: asm.beq(L["bit_set"])),
        (None, lambda L: asm.ldi(1, 0x00)),          # poison
        (None, lambda L: asm.halt()),
        ("bit_set", lambda L: asm.ldi(1, 0xFF)),
        (None, lambda L: asm.out(1)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xFF)
    dut._log.info("TEST-bit correctly read a set bit and BEQ consumed it")


@cocotb.test()
async def test_illegal_opcode(dut):
    """An unassigned opcode value (30) and an unassigned RR function (6)
    decode as NOP -- execution continues normally past them, not stuck
    or crashed, and the RR one writes no register."""
    prog = [
        asm.ldi(0, 0x11),
        asm.out(0),
        asm.raw(30),
        asm._rr(0, 1, 6),
        asm.out(0),          # still 0x11
        asm.ldi(0, 0x22),
        asm.out(0),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x11)
    await run_to_value(dut, 0x22)
    dut._log.info("Execution continued normally past an unassigned opcode and RR function")


@cocotb.test()
async def test_in(dut):
    """IN captures the host-facing parallel data bus (ui_in) into a
    register; OUT echoes it back out uo_out."""
    prog = [
        asm.in_(0),
        asm.out(0),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog, ui_in_for_run=0x5A)
    await run_to_value(dut, 0x5A)
    dut._log.info("IN correctly captured the host data-in bus")


@cocotb.test()
async def test_call_ret_nested_four_deep(dut):
    """CALL/RET nest four deep (docs/isa.md Branch format: a 4-entry
    return stack). Each level outputs a marker on the way in and on the
    way back out, so a lost or wrong return address shows up as a
    missing or out-of-order marker; no misuse is flagged."""
    prog = asm.assemble([
        (None, lambda L: asm.call(L["s1"])),
        (None, lambda L: asm.ldi(0, 0xA0)), (None, lambda L: asm.out(0)), (None, lambda L: asm.halt()),
        ("s1", lambda L: asm.call(L["s2"])),
        (None, lambda L: asm.ldi(0, 0xA1)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s2", lambda L: asm.call(L["s3"])),
        (None, lambda L: asm.ldi(0, 0xA2)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s3", lambda L: asm.call(L["s4"])),
        (None, lambda L: asm.ldi(0, 0xA3)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s4", lambda L: asm.ldi(0, 0xA4)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
    ])
    await reset_and_boot(dut, prog)
    for v in (0xA4, 0xA3, 0xA2, 0xA1, 0xA0):
        await run_to_value(dut, v)
    if GL:
        return
    core = dut.user_project.u_core
    assert int(core.call_ret_misuse_flag.value) == 0, "four nested CALLs are within the stack depth"
    assert int(core.return_valid.value) == 0, "every return address consumed"
    dut._log.info("four nested CALL/RET pairs returned in order")


@cocotb.test()
async def test_call_ret_stack_high_addresses(dut):
    """Every return-stack entry holds full 9-bit addresses, both ways: a
    4-deep chain called from words 390+ (bits 8 and 7 set in every entry)
    returns in order, then a 4-deep chain from low words replaces them."""
    def chain(tag, base_out):
        return [
            (f"{tag}0", lambda L: asm.call(L[f"{tag}1"])),
            (None, lambda L, v=base_out: asm.ldi(0, v)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
            (f"{tag}1", lambda L: asm.call(L[f"{tag}2"])),
            (None, lambda L: asm.ret()),
            (f"{tag}2", lambda L: asm.call(L[f"{tag}3"])),
            (None, lambda L: asm.ret()),
            (f"{tag}3", lambda L, v=base_out + 1: asm.ldi(0, v)),
            (None, lambda L: asm.out(0)),
            (None, lambda L: asm.ret()),
        ]
    low = asm.assemble([
        (None, lambda L: asm.jmp(390)),
        ("lo", lambda L: asm.call(L["l0"])),
        (None, lambda L: asm.halt()),
    ] + chain("l", 0xD0))
    high = asm.assemble([
        (None, lambda L: asm.call(L["h0"])),
        (None, lambda L: asm.jmp(1)),               # back to page 0: "lo"
    ] + chain("h", 0xE0), origin=390)
    prog = low + [asm.nop()] * (390 - len(low)) + high
    await reset_and_boot(dut, prog)
    for v in (0xE1, 0xE0, 0xD1, 0xD0):
        await run_to_value(dut, v, max_cycles=400)
    if not GL:
        assert int(dut.user_project.u_core.call_ret_misuse_flag.value) == 0
    dut._log.info("4-deep chains from words 390+ and from page 0 both returned in order")


@cocotb.test()
async def test_call_ret_fifth_call_overflows(dut):
    """A fifth pending CALL drops the oldest return address and sets the
    sticky misuse flag (docs/isa.md Branch format). The four newest still
    return in order; the fifth RET finds the stack empty, so it is an
    orphan RET and jumps to the stale bottom entry (s1's continuation)."""
    prog = asm.assemble([
        (None, lambda L: asm.call(L["s1"])),
        (None, lambda L: asm.halt()),            # dropped return address -- never reached
        ("s1", lambda L: asm.call(L["s2"])),
        ("r1", lambda L: asm.ldi(0, 0xB1)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s2", lambda L: asm.call(L["s3"])),
        (None, lambda L: asm.ldi(0, 0xB2)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s3", lambda L: asm.call(L["s4"])),
        (None, lambda L: asm.ldi(0, 0xB3)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s4", lambda L: asm.call(L["s5"])),
        (None, lambda L: asm.ldi(0, 0xB4)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
        ("s5", lambda L: asm.ldi(0, 0xB5)), (None, lambda L: asm.out(0)), (None, lambda L: asm.ret()),
    ])
    await reset_and_boot(dut, prog)
    for v in (0xB5, 0xB4, 0xB3, 0xB2, 0xB1):
        await run_to_value(dut, v)
    if GL:
        return
    core = dut.user_project.u_core
    assert int(core.call_ret_misuse_flag.value) == 1, "the fifth pending CALL should have set the sticky misuse flag"
    dut._log.info("fifth nested CALL dropped the oldest return address and flagged misuse")


@cocotb.test(skip=GL)  # observes only an internal flag
async def test_ret_without_call_misuse_flag(dut):
    """An 'orphan' RET -- executed with no pending return address
    (return_valid=0) -- silently jumps to the return stack's top entry,
    here its reset value, 0 (docs/isa.md Branch format section), and sets the same
    sticky call_ret_misuse_flag. Confirmed via direct hierarchical probe;
    the flag has no opcode-visible port by design."""
    prog = [asm.ret()]  # address 0: orphan RET, no CALL has ever executed
    await reset_and_boot(dut, prog)
    core = dut.user_project.u_core
    await ClockCycles(dut.clk, 30)  # RET->PC0->RET loops harmlessly; flag is sticky either way
    assert int(core.call_ret_misuse_flag.value) == 1, "orphan RET (return_valid=0) should set the sticky misuse flag"
    assert int(core.return_valid.value) == 0, "return_valid should remain 0 -- RET consumes nothing when nothing was pending"
    dut._log.info("orphan RET correctly flagged via call_ret_misuse_flag")


@cocotb.test(skip=GL)  # observes only an internal flag; behavior covered by test_illegal_opcode
async def test_illegal_opcode_sets_flag(dut):
    """An unassigned opcode (30) decodes as NOP for execution purposes
    (already covered by test_illegal_opcode) but ALSO sets the sticky
    illegal_op_flag (docs/isa.md Undefined opcode behavior) -- confirmed
    via direct hierarchical probe, since firmware cannot observe this
    flag by design (formal/debug-visibility only)."""
    prog = [
        asm.ldi(0, 0x11),
        asm.out(0),
        asm.raw(30),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    core = dut.user_project.u_core
    await run_to_value(dut, 0x11)
    assert int(core.illegal_op_flag.value) == 0, "flag should still be clear before the illegal opcode executes"
    await ClockCycles(dut.clk, 10)  # let the raw(30) instruction finish its EXECUTE cycle
    assert int(core.illegal_op_flag.value) == 1, "unassigned opcode 30 should have set the sticky illegal_op_flag"
    dut._log.info("illegal opcode correctly set illegal_op_flag while still executing as NOP")


@cocotb.test(skip=GL)  # observes only an internal flag; behavior covered by test_illegal_opcode
async def test_illegal_rr_function_sets_flag(dut):
    """RR function codes 6 and 7 are illegal (docs/isa.md Reg-reg format):
    NOP for execution, but they set the sticky illegal_op_flag; the legal
    functions around them do not."""
    prog = [
        asm.ldi(0, 0x11),
        asm.mov(1, 0),      # legal RR functions first
        asm.sub(1, 0),
        asm.out(0),
        asm._rr(0, 1, 7),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    core = dut.user_project.u_core
    await run_to_value(dut, 0x11)
    assert int(core.illegal_op_flag.value) == 0, "legal RR functions must not set the illegal flag"
    await ClockCycles(dut.clk, 10)
    assert int(core.illegal_op_flag.value) == 1, "RR function 7 should have set the sticky illegal_op_flag"
    dut._log.info("illegal RR function set illegal_op_flag; legal ones did not")


@cocotb.test()
async def test_loop_does_not_touch_flag(dut):
    """LOOP's branch decision is entirely internal to LOOP itself -- it
    must not write the shared CMP/TEST-bit/WAIT flag (docs/isa.md LOOP
    row: 'Does not touch the shared flag'). Verified by setting flag=1
    via CMP immediately before a LOOP, then checking a following BEQ
    still takes -- if LOOP silently touched the flag, BEQ would not."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 5)),
        (None, lambda L: asm.ldi(1, 5)),
        (None, lambda L: asm.cmp_(0, 1)),          # flag <= (5==5) = 1
        (None, lambda L: asm.ldi(2, 2)),            # loop counter
        ("loop", lambda L: asm.nop()),              # trivial loop body
        (None, lambda L: asm.loop_(L["loop"], 2)),
        (None, lambda L: asm.beq(L["flag_still_set"])),  # takes only if LOOP left flag alone
        (None, lambda L: asm.ldi(3, 0x00)),          # poison: flag was clobbered
        (None, lambda L: asm.halt()),
        ("flag_still_set", lambda L: asm.ldi(3, 0xF1)),
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xF1)
    dut._log.info("LOOP left the shared flag untouched, as documented")


@cocotb.test()
async def test_shift_does_not_touch_flag(dut):
    """SHIFT must not write the shared flag (docs/isa.md SHIFT row:
    'SHIFT does not touch the shared flag') -- verified the same way as
    LOOP's equivalent property above: set flag=1 via CMP, SHIFT a
    register, confirm a following BEQ still takes."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 5)),
        (None, lambda L: asm.ldi(1, 5)),
        (None, lambda L: asm.cmp_(0, 1)),          # flag <= 1
        (None, lambda L: asm.shift(0, asm.SHIFT_LEFT)),
        (None, lambda L: asm.beq(L["flag_still_set"])),
        (None, lambda L: asm.ldi(3, 0x00)),          # poison
        (None, lambda L: asm.halt()),
        ("flag_still_set", lambda L: asm.ldi(3, 0xF2)),
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.halt()),
    ])
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xF2)
    dut._log.info("SHIFT left the shared flag untouched, as documented")


@cocotb.test()
async def test_wait_success_clears_flag(dut):
    """Every WAIT writes the shared flag on exit, uniformly -- 0 if the
    pin condition was met, 1 if it timed out (docs/isa.md WAIT row).
    test_wait_timeout already covers the timeout=1 path; this covers the
    success=0 path, which is otherwise never directly checked -- verified
    by pre-poisoning flag=1 via CMP, then a successful (non-timeout) WAIT,
    then a BNE that only takes if flag is genuinely 0."""
    prog = asm.assemble([
        (None, lambda L: asm.ldi(0, 5)),
        (None, lambda L: asm.ldi(1, 5)),
        (None, lambda L: asm.cmp_(0, 1)),             # flag <= 1 (poison state)
        (None, lambda L: asm.wait_(HOST_GO_BIT, 1)),  # unbounded; met once HOST_GO asserted
        (None, lambda L: asm.bne(L["flag_cleared"])), # needs flag=0 to take
        (None, lambda L: asm.ldi(3, 0x00)),            # poison: flag still 1
        (None, lambda L: asm.halt()),
        ("flag_cleared", lambda L: asm.ldi(3, 0xF3)),
        (None, lambda L: asm.out(3)),
        (None, lambda L: asm.halt()),
    ])
    uio_in_state = await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 20)  # let LDI/LDI/CMP run; confirm still blocked at WAIT
    assert int(dut.uo_out.value) == 0, "shouldn't have progressed past WAIT yet"
    uio_in_state |= 1 << HOST_GO_BIT
    dut.uio_in.value = uio_in_state
    await run_to_value(dut, 0xF3, max_cycles=50)
    dut._log.info("successful WAIT correctly cleared the shared flag to 0")


@cocotb.test()
async def test_boot_echo_and_saturation(dut):
    """LOAD-mode boot stream over-run (docs/architecture.md Pipeline LOAD):
    uo_out echoes the post-increment byte address mod 256 after every
    HOST_GO pulse, and the counter SATURATES at 1023 rather than
    wrapping. Streams a full 1024-byte image (byte 1023 = 0x5A) plus 2
    extra bytes encoding HALT. Over-run pulses must be no-ops
    (architecture.md LOAD): a wrapping counter would write them to
    addresses 0/1 (instruction 0 becomes HALT, nothing is printed), and
    one that kept writing at the saturated address would overwrite byte
    1023 (the program prints 0x08, not 0x5A)."""
    _ensure_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)

    image = asm.to_bytes([asm.load(0, 511), asm.out(0), asm.halt()])  # data[511] = byte 1023
    image += [0] * (1024 - len(image))
    image[1023] = 0x5A
    image += asm.to_bytes([asm.halt()])  # 2 over-run bytes

    uio_in_state = 0
    for k, b in enumerate(image, start=1):
        uio_in_state = await load_byte(dut, b, uio_in_state)
        expected = min(k, 1023) & 0xFF
        echo = int(dut.uo_out.value)
        assert echo == expected, f"boot echo after pulse {k}: got {echo:#x}, expected {expected:#x}"

    uio_in_state |= 1 << START_BIT
    dut.uio_in.value = uio_in_state
    await ClockCycles(dut.clk, 4)
    dut.uio_in.value = uio_in_state & ~(1 << START_BIT)
    await run_to_value(dut, 0x5A)
    dut._log.info("boot echo correct for all 1026 pulses; saturated, over-run pulses wrote nothing")


@cocotb.test()
async def test_boot_writes_last_byte(dut):
    """The 1024th boot pulse writes address 1023 (architecture.md LOAD:
    "A HOST_GO pulse at address 1023 writes/echoes that byte"). Nothing
    read that byte back, so dropping the last write -- an off-by-one in
    implementing saturation -- passed every gate (red-team rt05,
    docs/VAL.md section 17). Exactly 1024 pulses, then LOAD it back."""
    _ensure_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    image = asm.to_bytes([asm.load(0, 511), asm.out(0), asm.halt()])  # data[511] = byte 1023
    image += [0] * (1024 - len(image))
    image[1023] = 0x5A
    uio_in_state = 0
    for k, b in enumerate(image, start=1):
        uio_in_state = await load_byte(dut, b, uio_in_state, expect_echo=min(k, 1023) & 0xFF)
    uio_in_state |= 1 << START_BIT
    dut.uio_in.value = uio_in_state
    await ClockCycles(dut.clk, 4)
    dut.uio_in.value = uio_in_state & ~(1 << START_BIT)
    await run_to_value(dut, 0x5A, max_cycles=100)


@cocotb.test()
async def test_host_error_gated_until_start_fall(dut):
    """uio[6] driver-contention guard (docs/architecture.md LOAD): the
    chip must not drive HOST_ERROR while the host may still be holding
    START high -- uio_oe[6] stays 0 until START's synchronized falling
    edge, even though execution already began on its rising edge and
    firmware has already SET HOST_ERROR=1. Once START falls, the latched
    value reaches the pin with no firmware involvement."""
    _ensure_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)

    prog = [
        asm.set_pin(asm.SET_MODE_LEAVE, pin_index=START_BIT, value=1),  # HOST_ERROR = 1
        asm.ldi(0, 0x6B),
        asm.out(0),
        asm.halt(),
    ]
    uio_in_state = 0
    for b in asm.to_bytes(prog):
        uio_in_state = await load_byte(dut, b, uio_in_state)

    uio_in_state |= 1 << START_BIT
    dut.uio_in.value = uio_in_state
    # Hold START high well past the program finishing (marker + HALT).
    for c in range(60):
        await RisingEdge(dut.clk)
        assert _bit(int(dut.uio_oe.value), START_BIT) == 0, \
            f"uio_oe[6] asserted {c} cycles into the START-high window -- driver contention with host"
    assert int(dut.uo_out.value) == 0x6B, "program should already have run while START was held"

    dut.uio_in.value = uio_in_state & ~(1 << START_BIT)
    await ClockCycles(dut.clk, 6)  # 2-flop sync + edge detect + latch
    assert _bit(int(dut.uio_oe.value), START_BIT) == 1, "HOST_ERROR driver should enable after START falls"
    assert _bit(int(dut.uio_out.value), START_BIT) == 1, "latched HOST_ERROR=1 should reach the pin once gated open"
    dut._log.info("HOST_ERROR driver held off until START fell, then drove the latched value")


@cocotb.test()
async def test_reset_pin_state(dut):
    """docs/architecture.md "I/O register reset state": uo_out resets to
    0, uio_out to all-0, and uio_oe is 0 everywhere except HOST_STATUS
    (pin 5, hardwired output). Checked at power-up and again after a
    reset that lands mid-run, while uo_out shows a value and a protocol
    pin is driven -- simulation always reset from a quiet chip before,
    so a wrong uo_out reset value survived every simulation gate (blind
    mutation campaign, docs/VAL.md section 20)."""

    def check(when):
        assert int(dut.uo_out.value) == 0, f"{when}: uo_out={dut.uo_out.value}"
        assert int(dut.uio_out.value) == 0, f"{when}: uio_out={dut.uio_out.value}"
        assert int(dut.uio_oe.value) == 1 << HOST_STATUS_BIT, f"{when}: uio_oe={dut.uio_oe.value}"

    _ensure_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    check("during the power-up reset")
    dut.rst_n.value = 1
    for k in range(3):
        await RisingEdge(dut.clk)
        check(f"{k + 1} cycle(s) after the power-up reset, in LOAD")

    prog = [asm.ldi(0, 0xA5), asm.out(0), asm.set_pin(asm.SET_MODE_PUSH_PULL, 0, 1), asm.halt()]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0xA5, max_cycles=60)
    await ClockCycles(dut.clk, 10)
    assert int(dut.uio_oe.value) & 1, "SET did not drive pin 0 (test precondition)"

    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    check("during a mid-run reset")
    dut.rst_n.value = 1
    for k in range(5):
        await RisingEdge(dut.clk)
        check(f"{k + 1} cycle(s) after a mid-run reset, in LOAD")


@cocotb.test()
async def test_reset_during_pending_writeback(dut):
    """docs/architecture.md: a LOAD/LOADX writeback lands in the next
    instruction's FETCH_LO, and "Reset values": R0-R3 = 0 after any
    reset. A reset that lands while that writeback is still pending must
    not let it complete later. Sweeps the reset over every cycle of a
    loop that keeps a LOAD's writeback in flight, then boots a program
    that OUTs R0-R3 and halts: every register must still read 0 (the
    stale writeback's destination is whatever the reset left in its
    Rd latch, so all four are checked). The first program leaves 0xC3
    at SRAM address 10, which is what the SRAM read register returns in
    the restarted chip's first FETCH_LO (the 5-word check program stops
    the boot counter at 10), so a stale writeback shows as 0xC3 rather
    than by luck as 0. With two threads the writeback lands the cycle
    after its commit whatever the state, so a surviving one would land in
    the first LOAD-mode cycle after reset instead, with SRAM byte 0 --
    also 0xC3 here. Found by the blind mutation campaign: deleting
    pending_lx_writeback's reset survived every simulation gate."""
    # Every byte a stale writeback could carry is nonzero: SRAM byte 0
    # (read in LOAD mode after reset), the LOAD's data, and the low byte
    # of the instruction after the LOAD (its FETCH_LO read).
    loop = [
        asm.ldi(3, 0xC3),    # word 0: byte 0 = 0xC3
        asm.store(3, 0xC3),  # word 1: data[0xC3] = 0xC3
        asm.load(1, 0xC3),   # word 2: R1 <= 0xC3; writeback pending in word 3's FETCH_LO
        asm.jmp(2),          # word 3: low byte 0x08
        asm.nop(),           # word 4: never executed
        asm.ldi(3, 0xC3),    # word 5, never executed: low byte 0xC3 at SRAM address 10
    ]
    check_prog = [asm.out(0), asm.out(1), asm.out(2), asm.out(3), asm.halt()]
    for k in range(0, 24):
        await reset_and_boot(dut, loop)
        await ClockCycles(dut.clk, k)
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 3)
        await reset_and_boot(dut, check_prog)
        for _ in range(40):
            await RisingEdge(dut.clk)
            assert dut.uo_out.value.is_resolvable and int(dut.uo_out.value) == 0, \
                f"reset {k} cycles after START: a register read {dut.uo_out.value} after restart, spec says 0"


@cocotb.test()
async def test_host_handshake_in_out(dut):
    """The runtime host protocol, end to end (docs/architecture.md Host
    handshake): both directions host-initiated 4-phase exchanges ending
    on firmware's HOST_STATUS fall. Firmware echoes each host byte back,
    three times in a LOOP. The host follows only the level contract --
    wait for HOST_STATUS, never count cycles -- requires HOST_STATUS to
    be actually driven (uio_oe[5]), and turns every transfer around with
    ZERO gap: it raises HOST_GO for the next exchange the instant it sees
    the previous one complete. Under the old firmware-initiated OUT
    sequence that exact turnaround deadlocked both sides (nothing acked
    the host's final HOST_GO fall), which is what made the spec change."""
    go = HOST_GO_BIT
    prog = asm.assemble([
        (None, lambda L: asm.ldi(1, 3)),
        # host -> firmware (IN)
        ("byte", lambda L: asm.wait_(go, 1)),
        (None, lambda L: asm.in_(0)),
        (None, lambda L: asm.set_pin(asm.SET_MODE_LEAVE, HOST_STATUS_BIT, 1)),
        (None, lambda L: asm.wait_(go, 0)),
        (None, lambda L: asm.set_pin(asm.SET_MODE_LEAVE, HOST_STATUS_BIT, 0)),
        # firmware -> host (OUT), host-initiated
        (None, lambda L: asm.wait_(go, 1)),
        (None, lambda L: asm.out(0)),
        (None, lambda L: asm.set_pin(asm.SET_MODE_LEAVE, HOST_STATUS_BIT, 1)),
        (None, lambda L: asm.wait_(go, 0)),
        (None, lambda L: asm.set_pin(asm.SET_MODE_LEAVE, HOST_STATUS_BIT, 0)),
        (None, lambda L: asm.loop_(L["byte"], 1)),
        (None, lambda L: asm.halt()),
    ])
    uio = await reset_and_boot(dut, prog)
    await ClockCycles(dut.clk, 10)
    assert host_status(dut) == 0, "HOST_STATUS should idle low after boot"

    async def exchange(uio):
        uio |= 1 << go
        dut.uio_in.value = uio
        await wait_host_status(dut, 1)
        return uio

    async def release(uio):
        uio &= ~(1 << go)
        dut.uio_in.value = uio
        await wait_host_status(dut, 0)
        return uio

    for byte in (0xA5, 0x3C, 0x81):
        dut.ui_in.value = byte          # host -> firmware
        uio = await exchange(uio)
        uio = await release(uio)
        uio = await exchange(uio)       # firmware -> host: request, zero gap
        got = int(dut.uo_out.value)
        uio = await release(uio)
        assert got == byte, f"echoed {got:#x}, sent {byte:#x}"
    dut._log.info("3 bytes round-tripped, zero-gap turnarounds, both directions host-initiated")


@cocotb.test()
async def test_halt_holds_pins(dut):
    """HALT freezes everything (docs/isa.md HALT row): all outputs,
    uio_oe included, hold their last-driven state; pins are NOT released
    and HOST_STATUS is not touched. Configures a mix of drive modes and
    host pins, halts, then wiggles every input for 100 cycles and checks
    no output moves. Previously only uo_out was checked after HALT."""
    prog = [
        asm.set_pin(asm.SET_MODE_PUSH_PULL, 0, 1),
        asm.set_pin(asm.SET_MODE_OPEN_DRAIN, 1, 0),   # actively pulling low
        asm.set_pin(asm.SET_MODE_PUSH_PULL, 7, 0),
        asm.set_pin(asm.SET_MODE_LEAVE, HOST_STATUS_BIT, 1),
        asm.set_pin(asm.SET_MODE_LEAVE, START_BIT, 1),  # HOST_ERROR
        asm.ldi(0, 0x5D),
        asm.out(0),
        asm.halt(),
    ]
    await reset_and_boot(dut, prog)
    await run_to_value(dut, 0x5D, max_cycles=80)
    await ClockCycles(dut.clk, 10)
    if not GL:
        assert int(dut.user_project.u_core.halted.value) == 1

    oe, out = int(dut.uio_oe.value), int(dut.uio_out.value)
    expect_oe = {0: 1, 1: 1, 4: 0, 5: 1, 6: 1, 7: 1}
    expect_out = {0: 1, 1: 0, 5: 1, 6: 1, 7: 0}
    for b, v in expect_oe.items():
        assert _bit(oe, b) == v, f"uio_oe[{b}]={_bit(oe, b)}, expected {v} at HALT"
    for b, v in expect_out.items():
        assert _bit(out, b) == v, f"uio_out[{b}]={_bit(out, b)}, expected {v} at HALT"

    import random
    rng = random.Random(7)
    for c in range(100):
        dut.uio_in.value = rng.randint(0, 255) & ~(1 << START_BIT)
        dut.ui_in.value = rng.randint(0, 255)
        await RisingEdge(dut.clk)
        assert int(dut.uio_oe.value) == oe, f"uio_oe moved after HALT (cycle {c})"
        assert int(dut.uio_out.value) == out, f"uio_out moved after HALT (cycle {c})"
        assert int(dut.uo_out.value) == 0x5D, f"uo_out moved after HALT (cycle {c})"
    dut._log.info("all pins held their driven state through 100 cycles of input noise after HALT")


@cocotb.test()
async def test_pc_upper_half(dut):
    """The PC, the return register and next-PC are 9 bits wide (docs/isa.md
    "Branch" row): words 256-511 fetch bytes 512-1023 -- the data region
    -- and execute them like any other code. No other test runs code
    there, so every pc[8] bug (an 8-bit next_pc, a truncated retaddr, a
    wrap at 255) passed every simulation gate (RTL coverage, docs/VAL.md
    section 22). The boot image is padded so it lands code at:
      word 0    JMP 255
      word 255  LDI R0,0x11      -- then falls through 255 -> 256
      word 256  OUT R0           (0x11)
      word 257  CALL 400         -- retaddr = 258, pc[8] set both ways
      word 258  OUT R0           (0x5A, set by the subroutine)
      word 259  JMP 10           -- back across into the low half
      word 10   CALL 20          -- retaddr = 11 (bit 8 clears)
      word 11   OUT R0           (0x33)
      word 12   HALT
      word 20   LDI R0,0x33 / RET
      word 400  LDI R0,0x5A / RET
    """
    words = [asm.halt()] * 402
    words[0] = asm.jmp(255)
    words[255:260] = [asm.ldi(0, 0x11), asm.out(0), asm.call(400), asm.out(0), asm.jmp(10)]
    words[10:13] = [asm.call(20), asm.out(0), asm.halt()]
    words[20:22] = [asm.ldi(0, 0x33), asm.ret()]
    words[400:402] = [asm.ldi(0, 0x5A), asm.ret()]
    await reset_and_boot(dut, words)
    await run_to_value(dut, 0x11, max_cycles=40)
    await run_to_value(dut, 0x5A, max_cycles=40)
    await run_to_value(dut, 0x33, max_cycles=60)
    await ClockCycles(dut.clk, 20)
    assert int(dut.uo_out.value) == 0x33, "uo_out moved after HALT"
    dut._log.info("code in words 255-401 ran: fall-through to 256, CALL/RET above 255, JMP back")
