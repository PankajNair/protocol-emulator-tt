"""Black-box spec-conformance suite for protocol-emulator-tt.

Written from docs/isa.md, docs/architecture.md, docs/protocol_timing.md,
docs/info.md, docs/serial_engine.md and docs/threads.md only, against tb.v's pins. Every expected value cites the spec
sentence it comes from. `ASSUMPTION:` marks a reading the spec does not
force; `AMBIGUOUS:` marks a place where the spec admits two readings (the
test encodes the one judged intended).

Timing convention: exact cycle counts are always measured as the distance
between two edges of the *same kind* (e.g. two SET KEEP value changes on a
push-pull pin), so the constant output-stage latency cancels.
"""

import cocotb

from spec_helpers import (Asm, Chip, KEEP, PP, OD, INPUT, PIN_GO, PIN_STATUS,
                          PIN_ERROR, PROTOCOL_PINS, RESERVED_OPS, OP, enc_0op,
                          delay_cycles, fw_send, fw_recv, fw_ack, fw_out_flag,
                          ref_add, ref_xor, crc8, crc8_table)

PROTO_AND_ERR = (0, 1, 2, 3, 6, 7)


def data_pattern(i):
    """Deterministic data-region preload; distinct at the boundaries tested."""
    return (i * 37 + 11 + 0x5A * (i >> 8)) & 0xFF


DATA = [data_pattern(i) for i in range(512)]


async def new_chip(dut):
    return await Chip.create(dut)


def gap_prog(mid, pre=None, tail=None):
    """SET p0 PP 0 (configure) ... SET p0 KEEP 1 | mid | SET p0 KEEP 0 | HALT.
    The rise->fall distance is SET's own 3 cycles plus mid's occupancy."""
    a = Asm()
    a.set(0, 0, PP)
    a.delay(10)
    if pre:
        pre(a)
    a.set(0, 1, KEEP)
    mid(a)
    a.set(0, 0, KEEP)
    a.halt()
    if tail:
        tail(a)
    return a


async def measure_gap(chip, prog, timeout=60000, ext=None, during=None):
    await chip.run(prog, ext=ext)
    await chip.wait_drive(0, "0", 500, "p0 configured push-pull low")
    r = await chip.wait_drive(0, "1", 500, "marker rise")
    if during:
        await during(chip)
    f = await chip.wait_drive(0, "0", timeout, "marker fall")
    return f - r


# ===========================================================================
# Reset and LOAD-mode boot
# ===========================================================================
@cocotb.test()
async def test_reset_pin_state(dut):
    """architecture.md I/O register reset state: uio_out all-0; uio_oe 0 for
    protocol pins, uio[4], uio[6]; 1 for uio[5] (HOST_STATUS hardwired output
    'in every mode, including LOAD'); uo_out resets to 0."""
    chip = await new_chip(dut)
    await chip.reset()
    for _ in range(20):
        assert chip.uo() == 0, f"uo_out after reset = {chip.s_uo}"
        assert chip.out_int() == 0, f"uio_out after reset = {chip.s_out}"
        assert chip.oe_int() == 0x20, f"uio_oe after reset = {chip.s_oe}, spec 0b00100000"
        await chip.clk()


@cocotb.test()
async def test_boot_echo_ack_and_hiz(dut):
    """architecture.md LOAD: each HOST_GO pulse writes, increments, echoes
    the counter's low 8 bits post-increment on uo_out ('host ... expects
    echo == k mod 256'); HOST_STATUS acks each write and clears after
    HOST_GO is seen low; protocol pins and uio[6] Hi-Z throughout LOAD.
    300 bytes crosses the 8-bit echo wrap at 256."""
    chip = await new_chip(dut)
    await chip.reset()
    for k in range(1, 301):
        echo = await chip.load_byte((k * 13) & 0xFF)
        assert echo == (k & 0xFF), f"pulse {k}: echo {echo}, spec {k & 0xFF}"
        assert chip.drive(PIN_STATUS) == "0"
    assert not chip.load_violations, f"pin driven during LOAD: {chip.load_violations[:5]}"


@cocotb.test()
async def test_boot_held_strobe_is_one_write(dut):
    """architecture.md LOAD: 'chip: sees synchronized HOST_GO=0 -> clears
    HOST_STATUS' -- the ack holds while GO is held; a long-held strobe is
    one pulse ('each pulse writes ... then increments'), so the echo does
    not advance while held and the next pulse advances by exactly 1."""
    chip = await new_chip(dut)
    await chip.reset()
    assert await chip.load_byte(0x11) == 1
    chip.set_ui(0x22)
    await chip.clk(2)
    chip.set_ext(PIN_GO, 1)
    await chip.wait_until(lambda: chip.drive(PIN_STATUS) == "1", 200, "ack")
    for _ in range(80):
        await chip.clk()
        assert chip.drive(PIN_STATUS) == "1", "HOST_STATUS dropped while HOST_GO still high"
        assert chip.uo() == 2, f"echo moved while strobe held: {chip.s_uo}"
    chip.set_ext(PIN_GO, 0)
    await chip.wait_until(lambda: chip.drive(PIN_STATUS) == "0", 200, "ack clear")
    assert await chip.load_byte(0x33) == 3
    assert not chip.load_violations


@cocotb.test()
async def test_boot_counter_saturates_no_wrap(dut):
    """architecture.md: 'Byte-address counter saturates at 1023, does not
    wrap. A HOST_GO pulse at address 1023 writes/echoes that byte and stops
    advancing -- further pulses are harmless no-ops, not silent corruption
    of address 0'. Echo after pulse k = min(k,1023) & 0xFF. Extra pulses
    carry 0x00 which, if they landed on address 0, would turn the first
    LDI's value byte into 0x00. Each extra pulse 'is still acked like any
    other: HOST_STATUS rises with the echo showing 1023's low byte (0xFF)
    and clears on the HOST_GO fall' (load_byte waits for both edges)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xA5)
    a.out(0)
    a.halt()
    img = a.image() + [0] * (1024 - len(a.image()))
    await chip.reset()
    await chip.boot(img)  # checks every echo incl. 256/512/768 wraps
    assert chip.last_echo == 0xFF
    for _ in range(4):
        echo = await chip.load_byte(0x00)
        # architecture.md saturation bullet: 'A no-op pulse ... is still
        # acked like any other: HOST_STATUS rises with the echo showing
        # 1023's low byte (0xFF) and clears on the HOST_GO fall'.
        assert echo == 0xFF, f"echo after saturation {echo}"
        assert chip.drive(PIN_STATUS) == "0", "ack not cleared after HOST_GO fall"
    await chip.clk(3)
    await chip.start()
    hist = await chip.wait_uo(1)
    assert hist == [0xA5], f"program at address 0 corrupted by post-saturation pulses: {hist}"


@cocotb.test()
async def test_boot_saturated_pulses_do_not_rewrite_1023(dut):
    """architecture.md saturation bullet: 'A no-op pulse writes nothing
    (byte 1023 keeps its value) but is still acked like any other'. Byte
    1023 is data offset 511 (isa.md: LOAD address = 512 + imm); extra
    pulses carry 0xC3 and must not land there."""
    chip = await new_chip(dut)
    a = Asm()
    a.load(0, 511)
    a.out(0)
    a.halt()
    img = a.image() + [0] * (1023 - len(a.image())) + [0x5A]
    await chip.reset()
    await chip.boot(img)
    for _ in range(3):
        echo = await chip.load_byte(0xC3)  # returns only after ack rise+clear
        assert echo == 0xFF, f"no-op pulse echo {echo}, spec 0xFF"
    await chip.clk(3)
    await chip.start()
    hist = await chip.wait_uo(1)
    assert hist == [0x5A], f"byte 1023 after extra pulses: {hist} (0xC3 = reading B)"


@cocotb.test()
async def test_boot_byte_order_low_first(dut):
    """architecture.md LOAD: 'low byte of instruction 0 first, matching
    FETCH_LO/FETCH_HI's own PC*2/PC*2+1 order'. LDI R0,0x0F = 0x200F streams
    0x0F,0x20; swapped it would decode as opcode 1 (HALT) and never OUT."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x0F)
    a.out(0)
    a.halt()
    assert a.image()[:2] == [0x0F, 0x20]
    await chip.run(a)
    assert await chip.wait_uo(1) == [0x0F]


@cocotb.test()
async def test_uo_cleared_at_start(dut):
    """architecture.md: uo_out 'is explicitly re-cleared at the LOAD->FETCH_LO
    transition' so the last echo is not misread as OUT data."""
    chip = await new_chip(dut)
    await chip.reset()
    a = Asm()
    a.halt()
    img = a.image() + [0] * 5  # 7 bytes -> last echo 7
    await chip.boot(img)
    assert chip.uo() == 7
    await chip.clk(3)
    await chip.start()
    await chip.wait_until(lambda: chip.uo() == 0, 60, "uo_out cleared after START")
    for _ in range(200):
        await chip.clk()
        assert chip.uo() == 0, "uo_out changed though program never executes OUT"


@cocotb.test()
async def test_start_begins_execution_and_error_driver_gate(dut):
    """architecture.md LOAD: 'FSM exits LOAD on START's synchronized rising
    edge (PC=0, execution begins immediately), but uio_oe[6] stays 0 (input)
    until START's synchronized falling edge is also observed'; a SET of
    HOST_ERROR before the gate opens 'still latches internally and reaches
    the pin once the gate opens'.
    ASSUMPTION: holding START for 60 cycles is a legal pulse (the release
    deadline is 'TBD'); the gate opening within 20 cycles of release is a
    harness bound, not a spec number."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 1, PP)
    a.set(PIN_ERROR, 1)
    a.halt()
    await chip.reset()
    await chip.boot(a.image())
    await chip.clk(3)
    chip.mark()
    chip.set_ext(PIN_ERROR, 1)
    chip.in_load = False
    began = None
    for i in range(60):
        await chip.clk()
        assert chip.oe(PIN_ERROR) == "0", f"uio_oe[6] rose while host still drives START (cycle {i})"
        if began is None and chip.drive(0) == "1":
            began = i
    assert began is not None, "execution did not begin on START's rising edge (p0 never driven)"
    chip.set_ext(PIN_ERROR, 0)
    await chip.wait_until(lambda: chip.oe(PIN_ERROR) == "1", 20, "uio_oe[6] after START fall")
    await chip.clk(2)
    assert chip.drive(PIN_ERROR) == "1", "SET HOST_ERROR,1 issued before gate opened did not reach pin"


@cocotb.test()
async def test_error_gate_recloses_on_reset(dut):
    """architecture.md Reset values: the 'seen START fall' latch resets to 0
    'so HOST_ERROR's driver starts gated closed ... same rule applies after
    any reset'; uio_out resets 0, so an unset HOST_ERROR drives 0."""
    chip = await new_chip(dut)
    a = Asm()
    a.halt()
    await chip.run(a)
    await chip.wait_until(lambda: chip.oe(PIN_ERROR) == "1", 40, "gate open (first boot)")
    assert chip.drive(PIN_ERROR) == "0"
    await chip.reset()
    assert chip.oe(PIN_ERROR) == "0", "gate not closed by reset"
    await chip.boot(a.image())
    await chip.clk(20)
    assert chip.oe(PIN_ERROR) == "0"
    await chip.start()
    await chip.wait_until(lambda: chip.oe(PIN_ERROR) == "1", 40, "gate open (second boot)")
    assert not chip.load_violations


@cocotb.test()
async def test_host_go_after_start_is_not_a_boot_strobe(dut):
    """architecture.md: HOST_GO is the write-strobe 'During LOAD'; HOST_STATUS
    'During normal execution: firmware SETs it'. With a HALT program, GO
    pulses after START produce no echo and no ack."""
    chip = await new_chip(dut)
    a = Asm()
    a.halt()
    await chip.run(a)
    await chip.clk(20)
    for v in (0x12, 0x34, 0x56):
        chip.set_ui(v)
        chip.set_ext(PIN_GO, 1)
        for _ in range(30):
            await chip.clk()
            assert chip.uo() == 0 and chip.drive(PIN_STATUS) == "0"
        chip.set_ext(PIN_GO, 0)
        await chip.clk(30)
        assert chip.uo() == 0 and chip.drive(PIN_STATUS) == "0"


@cocotb.test()
async def test_reset_during_load_restarts_counter(dut):
    """architecture.md: 'Reset -> LOAD'; reset values apply to everything.
    Reset mid-boot (with HOST_GO high mid-handshake) restarts the byte
    counter: the first echo after reset is 1 again."""
    chip = await new_chip(dut)
    await chip.reset()
    for b in range(10):
        await chip.load_byte(b)
    chip.set_ui(0x77)
    chip.set_ext(PIN_GO, 1)
    await chip.clk(3)
    await chip.reset()
    a = Asm()
    a.ldi(1, 0x3C)
    a.out(1)
    a.halt()
    await chip.boot(a.image())  # echo checked from 1
    await chip.clk(3)
    await chip.start()
    assert await chip.wait_uo(1) == [0x3C]


def _dirty_prog():
    a = Asm()
    a.ldi(1, 0x99)
    a.ldi(2, 0x98)
    a.ldi(3, 0x97)
    a.cmp(1, 1)          # flag = 1
    a.set(0, 1, PP)
    a.set(2, 0, OD)
    a.set(PIN_ERROR, 1)
    a.set(PIN_STATUS, 1)
    a.call("sub")        # return-valid = 1
    a.label("sub")
    a.ldi(0, 0x77)
    a.out(0)
    a.label("spin")
    a.delay(300)
    a.jmp("spin")
    return a


def _clean_check_prog():
    """Fails (OUT 0xEE) unless flag == 0 and R0..R3 == 0 at entry."""
    a = Asm()
    a.beq("bad")                     # flag reset value 0 -> not taken
    a.cmp(0, 1); a.bne("bad")
    a.cmp(1, 2); a.bne("bad")
    a.cmp(2, 3); a.bne("bad")        # R0==R1==R2==R3
    a.ldi(0, 0)
    a.cmp(0, 1); a.bne("bad")        # ... == 0
    a.ldi(0, 0x3C); a.out(0); a.halt()
    a.label("bad")
    a.ldi(0, 0xEE); a.out(0); a.halt()
    return a


@cocotb.test()
async def test_reset_mid_execution_sweep(dut):
    """architecture.md Reset values: 'PC=0, R0-R3=0, compare/test flag=0 ...
    A reset asserting mid-fetch ... unconditionally returns to LOAD -- the
    in-flight fetch is simply discarded'. Reset is asserted at a sweep of
    offsets after START (covering FETCH_LO/FETCH_HI/EXECUTE of the first
    instructions and the middle of a DELAY); each time the pins must return
    to the reset state and a fresh boot must see clean registers and flag."""
    chip = await new_chip(dut)
    dirty, clean = _dirty_prog(), _clean_check_prog()
    for d in list(range(0, 16)) + [17, 19, 23, 29, 40, 60, 200, 450]:
        await chip.run(dirty)
        await chip.clk(d)
        await chip.reset()
        assert chip.uo() == 0, f"d={d}: uo_out {chip.s_uo}"
        assert chip.out_int() == 0, f"d={d}: uio_out {chip.s_out}"
        assert chip.oe_int() == 0x20, f"d={d}: uio_oe {chip.s_oe}"
        await chip.boot(clean.image())
        await chip.clk(3)
        await chip.start()
        hist = await chip.wait_uo(1, settle=20)
        assert hist == [0x3C], f"reset at d={d}: state not clean after reset ({hist})"
        assert chip.pin_hist(0) == ["Z"] and chip.pin_hist(2) == ["Z"], \
            f"d={d}: drive mode survived reset"


@cocotb.test()
async def test_registers_reset_to_zero_each(dut):
    """isa.md Register file: 'Reset value: all registers 0.' Each register is
    read out separately through the OUT handshake (zero would be invisible on
    uo_out's history)."""
    chip = await new_chip(dut)
    a = Asm()
    for r in range(4):
        fw_send(a, r)
    a.halt()
    await chip.run(_dirty_prog())
    await chip.clk(50)
    await chip.reset()
    await chip.boot(a.image())
    await chip.clk(3)
    await chip.start()
    vals = await chip.host_read_n(4)
    assert vals == [0, 0, 0, 0], f"R0..R3 after reset = {vals}"


# ===========================================================================
# Single opcodes
# ===========================================================================
@cocotb.test()
async def test_nop_any_low_bits(dut):
    """isa.md NOP row: 'the all-zero 16-bit word (and any word with just the
    top 5 bits zero ...) a valid NOP encoding'. NOPs with arbitrary low bits
    change no register or flag."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x12)
    a.ldi(1, 0x34)
    a.cmp(0, 0)                       # flag 1
    for low in (0x7FF, 0x555, 0x2AA, 0x001, 0x400):
        a.nop(low)
    a.out(0)
    a.out(1)
    fw_out_flag(a, 2, 0x50)
    a.cmp(0, 1)                       # flag 0
    a.nop(0x7FF)
    fw_out_flag(a, 2, 0x60)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(4) == [0x12, 0x34, 0x51, 0x60]


@cocotb.test()
async def test_ldi_all_registers(dut):
    """isa.md LDI: 'load immediate -> Rd', 8-bit value in imm(7:0).
    ASSUMPTION: imm(8), stated 'unused', is ignored (tested with it set)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xFF)
    a.ldi(1, 0x80)
    a.ldi(2, 0x01)
    a.ldi(3, 0x7F)
    for r in range(4):
        a.out(r)
    a.ldi(0, 0x00); a.out(0)
    a.ldi(1, 0xA5, imm8=1); a.out(1)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(6) == [0xFF, 0x80, 0x01, 0x7F, 0x00, 0xA5]


@cocotb.test()
async def test_out_drives_all_bits_and_holds(dut):
    """isa.md OUT: 'drive Rd (all 8 bits) onto the host-facing parallel data
    bus in one shot'; architecture.md: uo_out is the DATA-OUT bus. HALT row:
    outputs hold their last-driven state."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(2, 0xA5); a.out(2)
    a.ldi(3, 0x5A); a.out(3)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(2) == [0xA5, 0x5A]
    for _ in range(300):
        await chip.clk()
        assert chip.uo() == 0x5A


@cocotb.test()
async def test_out_back_to_back_three_cycles(dut):
    """architecture.md: 'Uniform 3 cycles/instruction'. Three consecutive
    OUTs change uo_out exactly 3 cycles apart."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x01); a.ldi(1, 0x02); a.ldi(2, 0x03)
    a.out(0); a.out(1); a.out(2)
    a.halt()
    await chip.run(a)
    await chip.wait_uo(3)
    e = [c for (c, v) in chip.uo_edges() if v in (1, 2, 3)]
    assert len(e) == 3 and e[1] - e[0] == 3 and e[2] - e[1] == 3, f"OUT edge cycles {e}"


@cocotb.test()
async def test_in_reads_ui_in(dut):
    """isa.md IN: 'read the host-facing parallel data bus into Rd (all 8
    bits)'; architecture.md: ui_in is the DATA-IN bus. ui_in is changed long
    before the read so the stated 2-flop synchronizer has settled."""
    chip = await new_chip(dut)
    a = Asm()
    a.in_(1); a.out(1)
    a.wait(7, 1)
    a.in_(3); a.out(3)
    a.halt()
    await chip.run(a, ui=0xA5)
    assert await chip.wait_uo(1) == [0xA5]
    chip.set_ui(0x3C)
    await chip.clk(8)
    chip.set_ext(7, 1)
    assert await chip.wait_uo(2) == [0xA5, 0x3C]


@cocotb.test()
async def test_host_handshake_in_out_turnaround(dut):
    """architecture.md Host handshake: both directions host-initiated; 'back-
    to-back transfers in any order are safe with no minimum HOST_GO low
    time'; the host may change ui_in once it observes HOST_STATUS=1. The
    firmware is the spec's own IN and OUT sequences in a loop (the IN->OUT->
    IN turnaround that deadlocked in the earlier design)."""
    chip = await new_chip(dut)
    a = Asm()
    a.label("top")
    fw_recv(a, 0)
    fw_send(a, 0)
    a.jmp("top")
    await chip.run(a)
    for v in (0x00, 0xFF, 0xA5, 0x5A, 0x01, 0x80, 0x7E):
        await chip.host_write(v)
        got = await chip.host_read()
        assert got == v, f"echo of {v:#04x} came back {got!r}"


@cocotb.test()
async def test_set_push_pull(dut):
    """isa.md SET: mode 01 = 'configure push-pull and drive value
    immediately (oe=1, out=value)'; mode 00 = 'just drive value per whatever
    mode is currently configured'."""
    chip = await new_chip(dut)
    a = Asm()
    for v, m in ((1, PP), (0, PP), (1, KEEP), (0, KEEP), (1, KEEP)):
        a.set(0, v, m)
        a.delay(30)
    a.halt()
    await chip.run(a)
    await chip.clk(400)
    assert chip.pin_hist(0) == ["Z", "1", "0", "1", "0", "1"], chip.pin_hist(0)


@cocotb.test()
async def test_set_open_drain(dut):
    """isa.md SET: mode 10 = open-drain, 'value=1 -> release, oe=0 ...;
    value=0 -> drive low, oe=1, out=0'; mode 00 then follows open-drain."""
    chip = await new_chip(dut)
    a = Asm()
    for v, m in ((0, OD), (1, OD), (0, KEEP), (1, KEEP), (0, KEEP)):
        a.set(1, v, m)
        a.delay(30)
    a.halt()
    await chip.run(a, ext={1: 1})  # external pull-up
    await chip.clk(400)
    assert chip.pin_hist(1) == ["Z", "0", "Z", "0", "Z", "0"], chip.pin_hist(1)


@cocotb.test()
async def test_set_input_mode_is_sticky(dut):
    """isa.md SET: mode 11 = 'configure input (oe forced 0, value
    ignored)'; mode is 'sticky', so a later mode-00 SET on that pin drives
    nothing until a mode is configured again."""
    chip = await new_chip(dut)
    a = Asm()
    for v, m in ((1, PP), (1, INPUT), (1, KEEP), (0, KEEP), (0, PP)):
        a.set(3, v, m)
        a.delay(30)
    a.halt()
    await chip.run(a)
    await chip.clk(400)
    assert chip.pin_hist(3) == ["Z", "1", "Z", "0"], chip.pin_hist(3)


@cocotb.test()
async def test_unconfigured_pins_are_inputs(dut):
    """isa.md SET: 'Reset: all 5 protocol pins ... start in input mode ...
    a SET/OUTB targeting an unconfigured pin is a harmless no-op'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xFF)
    a.set(0, 1, KEEP)
    a.set(7, 0, KEEP)
    a.outb(0, 1, 0)
    a.outb(0, 3, 7)
    a.set(2, 1, PP)
    a.halt()
    await chip.run(a)
    await chip.wait_drive(2, "1", 200)
    await chip.clk(50)
    for p in (0, 1, 3, 7):
        assert chip.pin_hist(p, min_dwell=1) == ["Z"], f"unconfigured pin {p}: {chip.pin_hist(p, 1)}"


@cocotb.test()
async def test_pin_index_map_and_independence(dut):
    """architecture.md Pin map: pin_index 0-3 -> uio[3:0], 7 -> uio[7];
    'sticky per-pin drive-mode'. Configuring one pin touches no other."""
    chip = await new_chip(dut)
    for p in PROTOCOL_PINS:
        a = Asm()
        a.set(p, 1, PP)
        a.delay(20)
        a.set(p, 0, KEEP)
        a.halt()
        await chip.run(a)
        await chip.clk(150)
        assert chip.pin_hist(p) == ["Z", "1", "0"], f"pin_index {p}: {chip.pin_hist(p)}"
        for q in PROTOCOL_PINS:
            if q != p:
                assert chip.pin_hist(q, 1) == ["Z"], f"SET pin {p} disturbed uio[{q}]"
        assert chip.oe(PIN_GO) == "0" and chip.oe(PIN_STATUS) == "1"


@cocotb.test()
async def test_set_drive_is_atomic_at_pin(dut):
    """isa.md SET: mode change and value happen in the same SET ('configure
    push-pull and drive value immediately (oe=1, out=value)'). Checks that no
    intermediate drive state appears even for one cycle.
    ASSUMPTION: 'immediately' means oe and out reach the pin on the same
    cycle (a one-cycle 0 glitch before driving 1 would matter on a real bus)."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 1, PP); a.delay(10)
    a.set(0, 1, INPUT); a.delay(10)
    a.set(0, 1, PP); a.delay(10)
    a.set(1, 0, OD); a.delay(10)
    a.set(1, 1, KEEP); a.delay(10)
    a.halt()
    await chip.run(a, ext={1: 1})
    await chip.clk(150)
    assert chip.pin_hist(0, min_dwell=1) == ["Z", "1", "Z", "1"], chip.pin_hist(0, 1)
    assert chip.pin_hist(1, min_dwell=1) == ["Z", "0", "Z"], chip.pin_hist(1, 1)


@cocotb.test()
async def test_set_fixed_role_pins(dut):
    """architecture.md Pin map rule (1): 'a pin's oe is fixed by its role
    (hardwired for 4/5/6 ...), never by which opcode currently targets it,
    so SET/OUTB on a hardwired-input pin is a safe no-op'; SET on 5 is the
    'primary use: drive status'. isa.md SET row: 'On the fixed-role pins
    the mode field is ignored: their direction is set by role ..., so
    SET/OUTB to pin_index 5 (HOST_STATUS) or 6 (HOST_ERROR) drives only the
    value, and to pin_index 4 (HOST_GO, always an input) has no effect.'
    So every mode (00/01/10/11) on 5/6 drives the value with oe=1, leaves
    no sticky mode behind for a later OUTB, and nothing reaches pin 4."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(PIN_GO, 1, PP)
    a.set(PIN_GO, 1, KEEP)
    a.set(PIN_STATUS, 1, KEEP); a.delay(20)
    a.set(PIN_STATUS, 0, KEEP); a.delay(20)
    a.set(PIN_STATUS, 1, PP); a.delay(20)
    a.set(PIN_STATUS, 0, INPUT); a.delay(20)   # mode ignored: drives 0, oe stays 1
    a.set(PIN_STATUS, 1, INPUT); a.delay(20)   # drives 1 (value not ignored)
    a.set(PIN_STATUS, 0, OD); a.delay(20)      # drives 0
    a.set(PIN_STATUS, 1, OD); a.delay(20)      # drives 1 (not a release)
    a.ldi(0, 0x00)
    a.outb(0, PIN_STATUS, 0); a.delay(20)      # OUTB after OD/INPUT SETs: drives 0
    a.ldi(0, 0x80)
    a.outb(0, PIN_STATUS, 7); a.delay(20)      # drives 1
    a.set(PIN_STATUS, 0, KEEP); a.delay(20)
    a.delay(40)                                # HOST_ERROR gate (START fall) open by now
    a.set(PIN_ERROR, 1, INPUT); a.delay(20)    # drives 1, oe stays 1
    a.set(PIN_ERROR, 0, OD); a.delay(20)       # drives 0
    a.set(PIN_ERROR, 1, OD); a.delay(20)       # drives 1 (not a release)
    a.ldi(1, 0x01)
    a.outb(1, PIN_GO, 0)
    a.set(PIN_GO, 1, OD)
    a.set(PIN_GO, 0, INPUT)
    a.halt()
    await chip.run(a)
    oe5_low = oe4_high = False
    for _ in range(700):
        await chip.clk()
        oe4_high |= chip.oe(PIN_GO) != "0"
        oe5_low |= chip.oe(PIN_STATUS) != "1"
    assert not oe4_high, "uio_oe[4] (HOST_GO, hardwired input) went high"
    assert not oe5_low, "uio_oe[5] (HOST_STATUS, hardwired output) went low"
    h = chip.pin_hist(PIN_STATUS)
    assert h == ["0", "1", "0", "1", "0", "1", "0", "1", "0", "1", "0"], f"HOST_STATUS history {h}"
    e = chip.pin_hist(PIN_ERROR)
    assert e[-3:] == ["1", "0", "1"] and "Z" not in e[e.index("1"):], f"HOST_ERROR history {e}"
    assert chip.drive(PIN_STATUS) == "0"
    assert chip.drive(PIN_ERROR) == "1"
    assert chip.pin_hist(PIN_GO, 1) == ["Z"]


@cocotb.test()
async def test_outb_bit_select_push_pull(dut):
    """isa.md OUTB: 'drive pin = Rd[bit] (bit is 0 or 7)'; obeys the sticky
    push-pull mode. Rd is not modified. Encoding: isa.md sub-field packing,
    'For OUTB/INB, bit_select = 0 selects bit 0 and 1 selects bit 7'."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP); a.delay(20)
    a.ldi(0, 0x80)
    a.outb(0, 0, 7); a.delay(20)   # 1
    a.outb(0, 0, 0); a.delay(20)   # 0
    a.ldi(0, 0x01)
    a.outb(0, 0, 0); a.delay(20)   # 1
    a.outb(0, 0, 7); a.delay(20)   # 0
    a.out(0)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(1) == [0x01]
    assert chip.pin_hist(0) == ["Z", "0", "1", "0", "1", "0"], chip.pin_hist(0)


@cocotb.test()
async def test_outb_open_drain(dut):
    """isa.md OUTB: 'on an open-drain pin, Rd[bit]=1 releases and Rd[bit]=0
    drives low'."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(3, 1, OD); a.delay(20)
    a.ldi(1, 0x7E)
    a.outb(1, 3, 0); a.delay(20)   # 0 -> low
    a.ldi(1, 0x81)
    a.outb(1, 3, 7); a.delay(20)   # 1 -> release
    a.outb(2, 3, 7); a.delay(20)   # R2 = 0 -> low
    a.halt()
    await chip.run(a, ext={3: 1})
    await chip.clk(200)
    assert chip.pin_hist(3) == ["Z", "0", "Z", "0"], chip.pin_hist(3)


@cocotb.test()
async def test_outb_noop_on_input_and_host_go(dut):
    """isa.md OUTB: 'on an unconfigured (input) pin it's a no-op';
    architecture.md matrix: OUTB on pin 4 'no-op, oe hardwired 0'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xFF)
    a.set(1, 0, PP); a.delay(20)
    a.set(1, 0, INPUT); a.delay(20)
    a.outb(0, 1, 7)
    a.outb(0, 2, 0)
    a.outb(0, PIN_GO, 0)
    a.outb(0, PIN_GO, 7)
    a.set(0, 1, PP)
    a.halt()
    await chip.run(a)
    await chip.wait_drive(0, "1", 300)
    await chip.clk(30)
    assert chip.pin_hist(1) == ["Z", "0", "Z"], chip.pin_hist(1)
    assert chip.pin_hist(2, 1) == ["Z"]
    assert chip.pin_hist(PIN_GO, 1) == ["Z"]


@cocotb.test()
async def test_outb_status_and_error_pins(dut):
    """architecture.md matrix: OUTB on 5 and 6 is 'valid: drive from a live
    bit'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x80)
    a.outb(0, PIN_STATUS, 7); a.delay(20)
    a.outb(0, PIN_STATUS, 0); a.delay(20)
    a.delay(60)
    a.outb(0, PIN_ERROR, 7); a.delay(20)
    a.halt()
    await chip.run(a)
    await chip.clk(250)
    assert chip.pin_hist(PIN_STATUS)[:3] == ["0", "1", "0"], chip.pin_hist(PIN_STATUS)
    assert chip.drive(PIN_ERROR) == "1"


@cocotb.test()
async def test_inb_sets_one_bit(dut):
    """isa.md INB: 'set Rd[bit] = pin's current value, other bits of Rd
    untouched'. Pins: p1=1, p2=0, p7=1 (stable long before the reads)."""
    chip = await new_chip(dut)
    a = Asm()
    cases = [(0, 0x5A, 1, 0, 0x5B), (0, 0x5A, 1, 7, 0xDA), (1, 0xFF, 2, 0, 0xFE),
             (1, 0xFF, 2, 7, 0x7F), (2, 0x00, 7, 7, 0x80), (3, 0x00, 7, 0, 0x01),
             (0, 0xFF, 1, 0, 0xFF), (1, 0x00, 2, 7, 0x00)]
    for (r, init, pin, bit, _exp) in cases:
        a.ldi(r, init)
        a.inb(r, pin, bit)
        fw_send(a, r)
    a.halt()
    await chip.run(a, ext={1: 1, 2: 0, 7: 1})
    got = await chip.host_read_n(len(cases))
    assert got == [c[4] for c in cases], f"INB results {[hex(g) for g in got]}"


@cocotb.test()
async def test_inb_host_go(dut):
    """architecture.md matrix: INB on pin 4 'valid: sample without
    blocking'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(2, 0x41)
    a.inb(2, PIN_GO, 0)       # GO = 0 at start (host rule) -> 0x40
    a.out(2)
    a.wait(7, 1)
    a.ldi(3, 0x02)
    a.inb(3, PIN_GO, 7)       # GO = 1 -> 0x82
    a.out(3)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(1) == [0x40]
    chip.set_ext(PIN_GO, 1)
    await chip.clk(8)
    chip.set_ext(7, 1)
    assert await chip.wait_uo(2) == [0x40, 0x82]


@cocotb.test()
async def test_inb_and_wait_status_loopback(dut):
    """architecture.md matrix: WAIT/INB on pin 5 'reads back own driven value
    -- self-loopback ... defined'. Rule (2): uio_in reflects the pad even on
    a pin the chip drives (emulated by the harness pad model). DELAYs give
    the 2-flop synchronizer time; no loopback latency is stated."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(PIN_STATUS, 1)
    a.delay(20)
    a.ldi(0, 0x10)
    a.inb(0, PIN_STATUS, 0)          # -> 0x11
    a.out(0)
    a.wait(PIN_STATUS, 1, 31, 1)     # met -> flag 0
    a.beq("bad")
    a.wait(PIN_STATUS, 0, 20, 0)     # STATUS is 1 -> timeout -> flag 1
    a.bne("bad")
    a.set(PIN_STATUS, 0)
    a.delay(20)
    a.ldi(1, 0xFF)
    a.inb(1, PIN_STATUS, 7)          # -> 0x7F
    a.out(1)
    a.halt()
    a.label("bad")
    a.ldi(0, 0xEE); a.out(0); a.halt()
    await chip.run(a)
    assert await chip.wait_uo(2) == [0x11, 0x7F]


@cocotb.test()
async def test_shift(dut):
    """isa.md SHIFT: 'shift Rd by exactly 1 bit; imm(0) = direction, 0 =
    shift left, 1 = shift right ... Vacated bit is always 0 (plain logical
    shift -- no rotate'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x81); a.shift(0, False); a.out(0)        # 0x02
    a.ldi(0, 0x81); a.shift(0, True); a.out(0)         # 0x40
    a.ldi(1, 0xFF); a.shift(1, False); a.out(1)        # 0xFE
    a.shift(1, True); a.out(1)                         # 0x7F
    a.ldi(2, 0x01)
    for _ in range(7):
        a.shift(2, False)
    a.out(2)                                           # 0x80
    a.shift(2, False); a.out(2)                        # 0x00
    a.ldi(3, 0x80)
    for _ in range(7):
        a.shift(3, True)
    a.out(3)                                           # 0x01
    a.shift(3, True); a.out(3)                         # 0x00
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(8) == [0x02, 0x40, 0xFE, 0x7F, 0x80, 0x00, 0x01, 0x00]


@cocotb.test()
async def test_shift_does_not_touch_flag(dut):
    """isa.md SHIFT: 'SHIFT does not touch the shared flag' (rotate-through-
    flag was considered and rejected)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x01)
    a.ldi(1, 0x80)
    a.cmp(0, 0)              # flag 1
    a.shift(0, False)        # shifts out 0
    a.shift(0, True)
    fw_out_flag(a, 2, 0x10)  # 0x11
    a.cmp(0, 1)              # flag 0
    a.shift(1, False)        # shifts out a 1
    fw_out_flag(a, 2, 0x20)  # 0x20
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(2) == [0x11, 0x20]


@cocotb.test()
async def test_test_bit_every_index(dut):
    """isa.md TEST-bit: 'test bit N of Rd, set flag; imm = bit_index(3).
    Flag polarity: flag=1 iff the tested bit=1'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xA5)
    for b in range(8):
        a.test(0, b)
        fw_out_flag(a, 1, 0x10 * (b + 1))
    a.ldi(2, 0x5A)
    a.test(2, 0); fw_out_flag(a, 3, 0x90)
    a.test(2, 7); fw_out_flag(a, 3, 0xA0)
    a.test(2, 6); fw_out_flag(a, 3, 0xB0)
    a.halt()
    await chip.run(a)
    exp = [0x10 * (b + 1) | ((0xA5 >> b) & 1) for b in range(8)] + [0x90, 0xA0, 0xB1]
    assert await chip.wait_uo(len(exp)) == exp


@cocotb.test()
async def test_cmp_equality(dut):
    """isa.md CMP: 'Equality only: sets the shared flag to (Rd==Rs)'.
    Pairs differing in a single (top or bottom) bit must compare unequal."""
    chip = await new_chip(dut)
    cases = [(0, 1, 0x00, 0x00, 1), (0, 1, 0x80, 0x00, 0), (0, 1, 0x01, 0x00, 0),
             (2, 3, 0xFF, 0xFF, 1), (2, 3, 0xFF, 0x7F, 0), (3, 2, 0xFE, 0xFF, 0),
             (1, 2, 0x5A, 0x5A, 1), (1, 1, 0x33, 0x33, 1), (3, 0, 0x10, 0x01, 0)]
    a = Asm()
    exp = []
    for i, (ra, rb, x, y, f) in enumerate(cases):
        s = next(r for r in range(4) if r not in (ra, rb))
        a.ldi(ra, x)
        if rb != ra:
            a.ldi(rb, y)
        a.cmp(ra, rb)
        fw_out_flag(a, s, 0x10 * (i + 1))
        exp.append(0x10 * (i + 1) | f)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(len(exp)) == exp


@cocotb.test()
async def test_flag_last_writer_wins(dut):
    """isa.md CMP: 'Same physical flag as TEST-bit -- one flag register,
    last write wins'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x02)
    a.ldi(1, 0x03)
    a.cmp(0, 0); a.test(0, 0); fw_out_flag(a, 3, 0x10)   # 1 then 0 -> 0x10
    a.test(0, 1); a.cmp(0, 1); fw_out_flag(a, 3, 0x20)   # 1 then 0 -> 0x20
    a.cmp(0, 1); a.test(0, 1); fw_out_flag(a, 3, 0x30)   # 0 then 1 -> 0x31
    a.test(0, 0); a.cmp(1, 1); fw_out_flag(a, 3, 0x40)   # 0 then 1 -> 0x41
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(4) == [0x10, 0x20, 0x31, 0x41]


@cocotb.test()
async def test_branch_conditions(dut):
    """isa.md Branch format: cond 00 always, 01 if flag set (BEQ), 10 if
    flag clear (BNE). architecture.md: flag resets to 0."""
    chip = await new_chip(dut)
    a = Asm()
    a.beq("l1")                         # flag 0: not taken
    a.ldi(0, 1); a.out(0)
    a.label("l1")
    a.bne("l2")                         # taken
    a.ldi(0, 0xEE); a.out(0)
    a.label("l2")
    a.ldi(0, 2); a.out(0)
    a.cmp(0, 0)                         # flag 1
    a.beq("l3")                         # taken
    a.ldi(0, 0xEE); a.out(0)
    a.label("l3")
    a.bne("l4")                         # not taken
    a.ldi(0, 3); a.out(0)
    a.label("l4")
    a.jmp("l5")
    a.ldi(0, 0xEE); a.out(0)
    a.label("l5")
    a.ldi(0, 4); a.out(0)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(4) == [1, 2, 3, 4]


@cocotb.test()
async def test_jump_target_is_word_index(dut):
    """architecture.md: 'the branch/loop/call addr(9) field is a word index,
    not a byte address -- the fetch unit does the x2'. Literal targets 7 and
    4 (odd and even word indices)."""
    chip = await new_chip(dut)
    a = Asm()
    a.jmp(7)                           # 0
    a.ldi(0, 0xE1); a.out(0); a.halt()  # 1-3
    a.ldi(0, 0x44); a.out(0); a.halt()  # 4-6
    a.ldi(0, 0x77); a.out(0)           # 7-8
    a.jmp(4)                           # 9
    assert len(a.words()) == 10
    await chip.run(a)
    assert await chip.wait_uo(2) == [0x77, 0x44]


@cocotb.test()
async def test_call_ret_and_flag(dut):
    """isa.md: cond 11 = 'call (push return address ... then jump)'; RET
    'jumps to return-addr register'. CALL itself does not write the flag,
    but a subroutine's CMP does ('CALL also silently clobbers the shared
    flag if the subroutine uses CMP')."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 1)
    a.cmp(0, 0)                       # flag 1
    a.call("s1")
    fw_out_flag(a, 2, 0x10)           # 0x11 (preserved)
    a.cmp(0, 0)
    a.call("s2")
    fw_out_flag(a, 2, 0x20)           # 0x20 (clobbered by s2's CMP)
    a.ldi(2, 0x5A); a.out(2)
    a.halt()
    a.label("s1")
    a.ldi(3, 0xC3); a.out(3); a.ret()
    a.label("s2")
    a.cmp(0, 1)
    a.ldi(3, 0xC4); a.out(3); a.ret()
    await chip.run(a)
    assert await chip.wait_uo(5) == [0xC3, 0x11, 0xC4, 0x20, 0x5A]


@cocotb.test()
async def test_nested_call_returns_through_stack(dut):
    """isa.md Branch format (ISA v2): 'CALL/RET: a 4-entry return stack ...
    CALL pushes its own address + 1 and jumps; RET pops the top entry and
    jumps to it. Subroutines may therefore nest four deep'.
    (Pass 5 change: this test was test_nested_call_overwrites_return, which
    expected the v1 'second CALL ... silently overwrites it' loop; isa.md ISA
    v2 now says 'until then a single return-address register' and 'every v1
    program runs unchanged -- except one that nested CALLs on purpose and
    relied on the overwrite'.) Outer->inner->RET returns after the inner
    CALL (0x22, one marker pulse), the outer RET then returns to main
    (0x11, HALT): exactly one pulse, no loop."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.call("outer")
    a.ldi(0, 0x11); a.out(0); a.halt()
    a.label("outer")
    a.call("inner")
    a.ldi(0, 0x22); a.out(0)
    a.set(0, 1, KEEP)
    a.set(0, 0, KEEP)
    a.ret()
    a.label("inner")
    a.ret()
    await chip.run(a)
    await chip.clk(600)
    assert chip.uo_hist() == [0x22, 0x11], f"uo history {chip.uo_hist()} (spec: 0x22 then 0x11)"
    rises = [c for (c, s) in chip.pin_edges(0) if s == "1"]
    assert len(rises) == 1, f"{len(rises)} marker pulses, spec 1 (outer RET must reach main)"


@cocotb.test()
async def test_orphan_ret_jumps_to_reset_return_address(dut):
    """isa.md Branch format (ISA v2): an orphan RET 'still jumps to the top
    entry's stale value (0 if nothing was ever called) and leaves the count
    at 0'; 'Reset: all four entries 0, nothing pending' (architecture.md
    Reset values: 'return stack entries=0 and none pending'). SET/SET/RET
    from word 0 therefore repeats with a 9-cycle period. (Pass 5: docstring
    re-cited from the v1 'return-address register' text; behaviour
    unchanged.)"""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 1, PP)
    a.set(0, 0, KEEP)
    a.ret()
    a.ldi(0, 0xEE); a.out(0)
    a.halt()
    await chip.run(a)
    await chip.clk(400)
    assert chip.uo_hist() == [], f"fell through orphan RET: {chip.uo_hist()}"
    rises = [c for (c, s) in chip.pin_edges(0) if s == "1"]
    assert len(rises) >= 20
    d = {rises[i + 1] - rises[i] for i in range(1, len(rises) - 1)}
    assert d == {9}, f"loop period {d}, spec 3 x 3 cycles"


@cocotb.test()
async def test_loop_counts(dut):
    """isa.md LOOP: 'Decrements Rd, branches to addr if nonzero'; trailing 2
    bits select Rd. isa.md LOOP row: 'Rd is 8 bits and the decrement wraps:
    entered with Rd = 0, LOOP writes 255 and branches, so a loop body runs
    256 times.'"""
    chip = await new_chip(dut)
    for (r, n, expect) in [(1, 1, 1), (1, 2, 2), (0, 5, 5), (3, 3, 3), (2, 255, 255), (2, 0, 256)]:
        s = (r + 1) % 4
        a = Asm()
        a.set(0, 0, PP)
        a.ldi(r, n)
        a.ldi(s, 0)
        a.label("top")
        a.set(0, 1, KEEP)
        a.set(0, 0, KEEP)
        a.loop(r, "top")
        a.cmp(r, s)                   # Rd must now be 0
        fw_out_flag(a, s, 0x70)
        a.halt()
        await chip.run(a)
        hist = await chip.wait_uo(1, timeout=10000)
        rises = [c for (c, st) in chip.pin_edges(0) if st == "1"]
        assert len(rises) == expect, f"LOOP R{r} from {n}: {len(rises)} iterations, spec {expect}"
        if len(rises) > 2:
            assert {rises[i + 1] - rises[i] for i in range(len(rises) - 1)} == {9}
        assert hist == [0x71], f"R{r} not 0 after LOOP exit ({hist})"
    # isa.md LOOP row: 'entered with Rd = 0, LOOP writes 255 and branches'.
    for r in range(4):
        a = Asm()
        a.ldi(r, 0)
        a.loop(r, "t")
        a.ldi(r, 0xEE); a.out(r); a.halt()      # fall-through = wrong
        a.label("t")
        a.out(r)                                # must show 255
        a.halt()
        await chip.run(a)
        hist = await chip.wait_uo(1, timeout=500)
        assert hist == [0xFF], f"LOOP R{r} entered at 0: {hist}, spec writes 255 and branches"


@cocotb.test()
async def test_loop_does_not_touch_flag(dut):
    """isa.md LOOP: 'Does not touch the shared flag'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 3)
    a.cmp(0, 0)                       # flag 1
    a.label("l1")
    a.loop(1, "l1")                   # taken twice, falls once
    fw_out_flag(a, 2, 0x10)           # 0x11
    a.ldi(1, 2)
    a.cmp(0, 1)                       # flag 0
    a.label("l2")
    a.loop(1, "l2")
    fw_out_flag(a, 2, 0x20)           # 0x20
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(2) == [0x11, 0x20]


@cocotb.test()
async def test_halt_freezes_everything(dut):
    """isa.md HALT: 'Stops the thread that executes it; with the other thread
    stopped too -- always, in a program that never uses THREAD -- this
    freezes the FSM -- stops fetching, no further state changes.' (pass 6:
    citation updated for threads.md; this program never executes THREAD.)
    Earlier wording: 'Freezes the FSM -- stops fetching, no further state
    changes. All outputs (including uio_oe) hold their last-driven state;
    does not release pins or touch HOST_STATUS ... HOST_GO does not resume
    from HALT'."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 1, PP)
    a.set(2, 0, OD)
    a.set(PIN_STATUS, 1)
    a.ldi(0, 0x77)
    a.out(0)
    a.halt()
    a.set(0, 0, KEEP)
    a.ldi(0, 0x11); a.out(0)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(1) == [0x77]
    await chip.clk(40)
    snap = (chip.s_uo, chip.s_oe, chip.s_out)
    for i in range(6):
        chip.set_ext(PIN_GO, i & 1)
        chip.set_ui(0x5A ^ i)
        chip.set_ext(1, i & 1)
        for _ in range(100):
            await chip.clk()
            assert (chip.s_uo, chip.s_oe, chip.s_out) == snap, \
                f"state changed after HALT: {snap} -> {(chip.s_uo, chip.s_oe, chip.s_out)}"
    assert chip.drive(0) == "1" and chip.drive(2) == "0" and chip.drive(PIN_STATUS) == "1"


@cocotb.test()
async def test_reserved_opcodes_execute_as_nop(dut):
    """isa.md: 'Reserved/unused opcode encodings execute as NOP'; opcode
    table '30-31 reserved ... Executes as NOP' (21-24 are the serial
    engine's since 2026-11-04, 25-28 ISA v2's and 29 THREAD's since 2026-12;
    pass 5 narrowed RESERVED_OPS from 25-31, pass 6 from 29-31). THREAD
    cond 11 is included: threads.md 'cond 11 -- illegal: NOP +
    illegal-opcode flag' (opcode 29 with low bits 0x000 is now TSTART 0, so
    only cond-11 words of opcode 29 are NOPs). Each encoding (all-ones and
    all-zeros operand bits) leaves R0-R3, the flag and the pins untouched,
    falls through to the next word and takes 3 cycles (architecture.md: NOP
    is 3 cycles). The sticky illegal-opcode flag is not pin-visible and is
    not tested."""
    chip = await new_chip(dut)
    fails = []
    words = [(op, low) for op in RESERVED_OPS for low in (0x7FF, 0x000)]
    words += [(29, 0x7FF), (29, 0x003)]   # THREAD cond 11, addr 0x1FF / 0
    for i, (op, low) in enumerate(words):
        if True:  # keeps the indentation of the earlier nested op/low loop
            flag = i & 1
            a = Asm()
            a.ldi(0, 0x11); a.ldi(1, 0x22); a.ldi(2, 0x33); a.ldi(3, 0x44)
            a.set(0, 0, PP); a.delay(10)
            a.cmp(0, 0) if flag else a.cmp(0, 1)
            a.set(0, 1, KEEP)
            a.raw(enc_0op(op, low))
            a.set(0, 0, KEEP)
            for r in range(4):
                a.out(r)
            a.beq("t")
            a.ldi(0, 0x50); a.out(0); a.halt()
            a.label("t")
            a.ldi(0, 0x51); a.out(0); a.halt()
            await chip.run(a)
            await chip.wait_drive(0, "0", 500)
            r_ = await chip.wait_drive(0, "1", 500)
            f_ = await chip.wait_drive(0, "0", 500)
            hist = await chip.wait_uo(5, timeout=500, settle=20)
            exp = [0x11, 0x22, 0x33, 0x44, 0x50 | flag]
            other = [p for p in (1, 2, 3, 7) if chip.pin_hist(p, 1) != ["Z"]]
            if f_ - r_ != 6 or hist != exp or other:
                fails.append((op, hex(low), f_ - r_, hist, other))
    assert not fails, f"reserved opcodes not NOP (op, low, gap!=6, uo, pins): {fails}"


# ===========================================================================
# Timing (architecture.md Pipeline)
# ===========================================================================
def _uniform_cases():
    nopskip = lambda a, br: (br(a), a.nop(), a.label("tgt"))  # noqa: E731
    c = [
        ("NOP", None, lambda a: a.nop(), None),
        ("LDI", None, lambda a: a.ldi(1, 0x55), None),
        ("SET other pin", None, lambda a: a.set(1, 1, PP), None),
        ("OUT", None, lambda a: a.out(1), None),
        ("IN", None, lambda a: a.in_(1), None),
        ("SHIFT", None, lambda a: a.shift(1, False), None),
        ("TEST-bit", None, lambda a: a.test(1, 3), None),
        ("OUTB (input pin)", None, lambda a: a.outb(1, 2, 0), None),
        ("INB", None, lambda a: a.inb(1, 1, 0), None),
        ("LOAD", None, lambda a: a.load(1, 5), None),
        ("STORE", None, lambda a: a.store(1, 5), None),
        ("LOADX", None, lambda a: a.loadx(1, 2), None),
        ("CMP", None, lambda a: a.cmp(1, 2), None),
        ("JMP taken", None, lambda a: nopskip(a, lambda x: x.jmp("tgt")), None),
        ("BEQ not taken", None, lambda a: (a.beq("far")), None),
        ("BNE taken", None, lambda a: nopskip(a, lambda x: x.bne("tgt")), None),
        ("BEQ taken", lambda a: a.cmp(0, 0), lambda a: nopskip(a, lambda x: x.beq("tgt")), None),
        ("BNE not taken", lambda a: a.cmp(0, 0), lambda a: a.bne("far"), None),
        ("CALL", None, lambda a: nopskip(a, lambda x: x.call("tgt")), None),
        ("LOOP falls through", lambda a: a.ldi(1, 1), lambda a: a.loop(1, "far"), None),
        ("LOOP taken", lambda a: a.ldi(1, 2), lambda a: nopskip(a, lambda x: x.loop(1, "tgt")), None),
        ("DELAY 0", None, lambda a: a.delay(0, 0), None),
        # isa.md: reserved range is now `30-31` (21-24 the serial engine's,
        # 25-28 ISA v2's, 29 THREAD's; pass 5 changed this case from opcode
        # 25). Pass 6: 0xEFFF is opcode 29 cond 11, which threads.md makes
        # 'illegal: NOP + illegal-opcode flag' -- still a 3-cycle NOP.
        ("THREAD cond 11 (illegal)", None, lambda a: a.raw(enc_0op(29, 0x7FF)), None),
        ("reserved 30", None, lambda a: a.raw(enc_0op(30, 0x000)), None),
        # threads.md rule 1: 'One thread running: identical to a
        # single-thread core. Every instruction takes 3 cycles'. TID writes
        # the flag (0 here); TSTOP of the never-started thread 1 leaves one
        # thread running.
        ("TID", None, lambda a: a.tid(0x1FF), None),
        ("TSTOP (other stopped)", None, lambda a: a.tstop(0x0AA), None),
        # isa.md rows 19/20 are reg-reg ops; architecture.md: 'Uniform 3
        # cycles/instruction for everything -- ... register ops, all of it'.
        ("XOR", None, lambda a: a.xor(1, 2), None),
        ("XOR Rd,Rd", None, lambda a: a.xor(1, 1), None),
        ("ADD no carry", None, lambda a: a.add(1, 2), None),
        ("ADD carry", lambda a: (a.ldi(1, 0xFF), a.ldi(2, 0x01)), lambda a: a.add(1, 2), None),
        ("reserved 31", None, lambda a: a.raw(enc_0op(31, 0x123)), None),
        # isa.md rows 21/24: SCFG and SRD do not block (only STX and SRX
        # 'hold EXECUTE', architecture.md Serial engine), so 3 cycles.
        # Engine registers are 0 here (engine off); SCFG writes 0 to the
        # polynomial / an empty command, SRD reads status and CRC.
        ("SCFG k=6", None, lambda a: a.scfg(1, 6), None),
        ("SCFG cmd 0", None, lambda a: a.scfg(1, 15), None),
        ("SRD status", None, lambda a: a.srd(1, 0), None),
        ("SRD crc hi", None, lambda a: a.srd(1, 2), None),
        ("SRD other k", None, lambda a: a.srd(1, 9), None),
    ]
    return [(n, p, m, 6) for (n, p, m, _t) in c]


@cocotb.test()
async def test_uniform_three_cycles_per_instruction(dut):
    """architecture.md: 'Uniform 3 cycles/instruction for everything -- NOP,
    BRANCH, LOOP, CMP, SET, register ops, all of it'; LOAD/LOADX trailing
    writeback 'doesn't weaken this: FSM occupancy is still exactly 3'.
    Gap between two marker SETs around one instruction = 3 + 3. A branch
    that should be taken skips a NOP (which would add 3). 'far' is a trap
    label after HALT; reaching it means a wrongly-taken branch."""
    chip = await new_chip(dut)
    fails = []
    for (name, pre, mid, exp) in _uniform_cases():
        def tail(a):
            a.label("far")
            a.set(0, 1, KEEP)
            a.halt()
        prog = gap_prog(mid, pre=pre, tail=tail)
        try:
            g = await measure_gap(chip, prog, timeout=300)
        except AssertionError as e:
            fails.append((name, str(e)))
            continue
        if g != exp:
            fails.append((name, g))
    # RET: SET1 / CALL sub / SET0 ... sub: RET -> 3 + 3 + 3
    prog = gap_prog(lambda a: a.call("sub"), tail=lambda a: (a.label("sub"), a.ret()))
    g = await measure_gap(chip, prog, timeout=300)
    if g != 9:
        fails.append(("CALL+RET", g))
    assert not fails, f"instructions not 3 cycles (name, gap): {fails}"


@cocotb.test()
async def test_delay_exact_cycles(dut):
    """architecture.md: 'DELAY stays in EXECUTE ... (3+N cycles, N from the
    immediate)'; isa.md DELAY: 'cycles = mantissa << (exponent*5)', Rd field
    is the exponent. Gap = SET(3) + DELAY(3+N)."""
    chip = await new_chip(dut)
    fails = []
    for (m, e) in [(0, 0), (1, 0), (2, 0), (100, 0), (511, 0), (0, 1), (0, 3),
                   (1, 1), (3, 1), (511, 1), (1, 2), (2, 2), (1, 3)]:
        n = delay_cycles(m, e)
        g = await measure_gap(chip, gap_prog(lambda a, m=m, e=e: a.delay(m, e)), timeout=n + 200)
        if g != 6 + n:
            fails.append(((m, e), g, 6 + n))
    assert not fails, f"DELAY (mant,exp), gap, expected: {fails}"


@cocotb.test()
async def test_repurposed_rd_fields_leave_registers(dut):
    """isa.md: DELAY/WAIT/SET 'repurpose their otherwise-unused Rd field ...
    rather than a register select'; DELAY 'doesn't touch the regfile'."""
    chip = await new_chip(dut)
    a = Asm()
    for r in range(4):
        a.ldi(r, 0x10 * (r + 1))
    a.delay(2, 1)
    a.delay(0, 2)
    a.delay(0, 3)
    a.delay(5, 0)
    a.wait(1, 1, 1, 2)       # pin1 high -> met
    a.wait(2, 1, 3, 3)       # pin2 high -> met
    a.set(3, 1, PP)
    a.set(3, 0, OD)
    a.set(3, 1, INPUT)
    for r in range(4):
        a.out(r)
    a.halt()
    await chip.run(a, ext={1: 1, 2: 1})
    assert await chip.wait_uo(4) == [0x10, 0x20, 0x30, 0x40]


@cocotb.test()
async def test_wait_blocks_on_level(dut):
    """isa.md WAIT: 'block until pin==level'. architecture.md synchronizer
    paragraph, 'Exact reaction, at the pins: count rising clock edges from
    the first one that samples the pin at its new level as edge 1. Edges 1
    and 2 load the two synchronizer flops, and WAIT leaves EXECUTE at edge
    3. ... a SET straight after the WAIT changes its pin at edge 6. The same
    holds for a rising and a falling level.' Harness timing: the input is
    changed just after falling edge t, so edge 1 is the next rising edge and
    a pin change at edge 6 is first sampled at falling edge t+6. Checked on
    a protocol pin (1 and 7) and on HOST_GO, since 'every uio input goes
    through the same standard 2-flop synchronizer, uniformly'."""
    chip = await new_chip(dut)
    for pin in (1, 7, PIN_GO):
        a = Asm()
        a.set(0, 1, PP)
        a.wait(pin, 1)
        a.set(0, 0, KEEP)
        a.wait(pin, 0)
        a.set(0, 1, KEEP)
        a.halt()
        await chip.run(a)
        await chip.wait_drive(0, "1", 200)
        for _ in range(300):
            await chip.clk()
            assert chip.drive(0) == "1", f"WAIT p{pin},1 did not block"
        chip.set_ext(pin, 1)
        t1 = chip.cycle
        l1 = await chip.wait_drive(0, "0", 50) - t1
        for _ in range(300):
            await chip.clk()
            assert chip.drive(0) == "0", f"WAIT p{pin},0 did not block"
        chip.set_ext(pin, 0)
        t2 = chip.cycle
        l2 = await chip.wait_drive(0, "1", 50) - t2
        assert l1 == 6, f"pin {pin}: rising-level reaction {l1} cycles, spec edge 6"
        assert l2 == 6, f"pin {pin}: falling-level reaction {l2} cycles, spec edge 6"


@cocotb.test()
async def test_wait_timeout_exact_cycles(dut):
    """architecture.md: WAIT 'stays in EXECUTE until its pin condition is true
    or its own optional timeout counter expires (3+N if a timeout is set)';
    isa.md WAIT: cycles = mantissa << (exponent*5), mantissa = imm[4:0],
    exponent = Rd. Pin never reaches level -> gap = SET(3) + 3 + N."""
    chip = await new_chip(dut)
    fails = []
    for (m, e) in [(1, 0), (2, 0), (20, 0), (31, 0), (1, 1), (3, 1), (1, 2), (2, 2)]:
        n = delay_cycles(m, e)
        g = await measure_gap(chip, gap_prog(lambda a, m=m, e=e: a.wait(1, 1, m, e)), timeout=n + 200)
        if g != 6 + n:
            fails.append(((m, e), g, 6 + n))
    # level-0 wait on a pin held high
    g = await measure_gap(chip, gap_prog(lambda a: a.wait(2, 0, 7, 0)), ext={2: 1})
    if g != 13:
        fails.append(("level0 (7,0)", g, 13))
    assert not fails, f"WAIT timeout (mant,exp), gap, expected: {fails}"


@cocotb.test()
async def test_wait_writes_flag_always(dut):
    """isa.md WAIT: 'Every WAIT writes the shared flag on exit, uniformly, no
    exceptions: 0 if the pin condition was met, 1 if it timed out. For an
    unbounded WAIT this is always 0'."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 1)
    a.cmp(0, 0)                    # flag 1
    a.wait(7, 1)                   # unbounded, met when host raises p7
    fw_out_flag(a, 3, 0x10)        # 0x10
    a.cmp(0, 1)                    # flag 0
    a.wait(2, 1, 10, 0)            # p2 low -> timeout
    fw_out_flag(a, 3, 0x20)        # 0x21
    a.cmp(0, 0)                    # flag 1
    a.wait(7, 1, 31, 1)            # already met
    fw_out_flag(a, 3, 0x30)        # 0x30
    a.cmp(0, 0)
    a.wait(2, 0, 4, 0)             # level 0 met immediately (p2 low)
    fw_out_flag(a, 3, 0x40)        # 0x40
    a.halt()
    await chip.run(a)
    await chip.clk(100)
    assert chip.uo_hist() == [], "passed an unbounded WAIT with the pin low"
    chip.set_ext(7, 1)
    assert await chip.wait_uo(4) == [0x10, 0x21, 0x30, 0x40]


@cocotb.test()
async def test_wait_computed_zero_is_unbounded(dut):
    """isa.md WAIT: 'any encoding whose computed cycles is 0 -- not just the
    literal exponent=0,mantissa=0 case, e.g. exponent=2,mantissa=0 too --
    means no timeout (unbounded wait)'. Each exponent with mantissa 0 must
    stay blocked well past any timeout it could be mistaken for, then
    proceed with flag 0 once the pin rises."""
    chip = await new_chip(dut)
    for e, hold in ((0, 1500), (1, 2500), (2, 5000), (3, 40000)):
        a = Asm()
        a.cmp(0, 0)              # flag 1, so a 'met' exit must clear it
        a.wait(1, 1, 0, e)
        fw_out_flag(a, 3, 0x60)
        a.halt()
        await chip.run(a)
        await chip.clk(hold)
        assert chip.uo_hist() == [], f"WAIT exp={e} mant=0 exited without the pin: {chip.uo_hist()}"
        chip.set_ext(1, 1)
        assert await chip.wait_uo(1) == [0x60], f"exp={e}: flag after met unbounded WAIT"


@cocotb.test()
async def test_wait_tie_condition_wins(dut):
    """isa.md WAIT: 'If the pin condition becomes true on the exact same cycle
    the counter would expire, condition-met wins'. The pin rise is swept one
    cycle at a time across the expiry. Timeout exits occur at gap 6+N; met
    exits move 1:1 with the rise. Condition-wins means some run exits at
    exactly the timeout cycle with flag 0 (a timeout-first design would show
    flag 1 there and its latest met exit would be one cycle earlier).
    ASSUMPTION: both exits resolve in the same EXECUTE cycle, so 'same cycle
    as expiry' is observable as 'met-exit at the timeout exit time'."""
    chip = await new_chip(dut)
    m = 24
    t_to = 6 + m
    res = []
    for d in range(0, 46):
        a = Asm()
        a.set(0, 0, PP)
        a.delay(10)
        a.set(0, 1, KEEP)
        a.wait(1, 1, m, 0)
        a.set(0, 0, KEEP)
        a.beq("to")
        a.ldi(0, 0x11); a.out(0); a.halt()
        a.label("to")
        a.ldi(0, 0x22); a.out(0); a.halt()
        await chip.run(a)
        await chip.wait_drive(0, "0", 300)
        r = await chip.wait_drive(0, "1", 300)
        while chip.cycle < r + d:
            await chip.clk()
        chip.set_ext(1, 1)
        await chip.wait_drive(0, "0", 200)
        f = next(c for (c, st) in chip.pin_edges(0) if c > r and st == "0")
        hist = await chip.wait_uo(1, timeout=100, settle=5)
        res.append((d, hist[0], f - r))
    met = [(d, g) for (d, o, g) in res if o == 0x11]
    tos = [(d, g) for (d, o, g) in res if o == 0x22]
    assert met and tos, f"sweep did not span both outcomes: {res}"
    assert all(g == t_to for (_d, g) in tos), f"timeout exits not at 6+N={t_to}: {tos}"
    assert max(d for d, _ in met) < min(d for d, _ in tos), f"outcome not monotonic: {res}"
    gs = [g for _, g in met]
    assert all(gs[i + 1] - gs[i] in (0, 1) for i in range(len(gs) - 1)), f"met exits {met}"
    assert max(gs) == t_to, (f"no met exit at the expiry cycle ({t_to}); latest met exit "
                             f"{max(gs)} -> timeout won the tie. sweep: {res}")


@cocotb.test()
async def test_wait_open_drain_clock_stretch(dut):
    """isa.md WAIT row / SET open-drain: 'WAIT SCL,1 blocks until the slave
    actually releases the clock, not just until we do'. architecture.md
    rule (2): WAIT reads the pad. Pin 1 released (open-drain 1) while the
    'slave' holds it low; also, when the chip itself drives low, a timed
    WAIT for high times out (flag 1)."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(1, 1, OD)
    a.set(0, 1, PP)
    a.wait(1, 1)
    a.set(0, 0, KEEP)
    a.set(1, 0, KEEP)          # chip drives SCL low
    a.delay(20)
    a.wait(1, 1, 30, 0)        # pad low (own drive) -> timeout
    fw_out_flag(a, 2, 0x40)    # 0x41
    a.halt()
    await chip.run(a, ext={1: 0})
    await chip.wait_drive(0, "1", 200)
    for _ in range(300):
        await chip.clk()
        assert chip.drive(1) == "Z", "open-drain 1 should release the pin"
        assert chip.drive(0) == "1", "WAIT passed while slave holds the line low"
    chip.set_ext(1, 1)  # slave releases, pull-up wins
    await chip.wait_drive(0, "0", 50)
    assert await chip.wait_uo(1) == [0x41]


@cocotb.test()
async def test_load_preloaded_data_region(dut):
    """isa.md Data memory: bytes 512-1023 are data; LOAD 'Address = 512 +
    imm (imm(9) reaches the full 512-byte data region)'; architecture.md:
    LOAD-mode boot 'streams the full 1024 bytes' and 'the host can preload a
    CRC table or config constants through the exact same boot sequence'.
    Also: a STORE over a preloaded byte is read back."""
    chip = await new_chip(dut)
    offs = [0, 1, 7, 8, 255, 256, 300, 510, 511]
    assert DATA[0] != DATA[256] and DATA[255] != DATA[511]
    a = Asm()
    for i, o in enumerate(offs):
        r = i % 4
        a.load(r, o)
        fw_send(a, r)
    a.ldi(2, 0xC6)
    a.store(2, 7)
    a.load(3, 7)
    fw_send(a, 3)
    a.load(1, 8)       # neighbour untouched
    fw_send(a, 1)
    a.halt()
    await chip.run(a, data=DATA)
    got = await chip.host_read_n(len(offs) + 2)
    assert got == [DATA[o] for o in offs] + [0xC6, DATA[8]], f"LOAD results {got}"


@cocotb.test()
async def test_store_load_roundtrip(dut):
    """isa.md STORE: 'write Rd's value to data memory, address = 512 + imm';
    LOADX address = 512 + Rs. architecture.md: 'STORE writes cleanly within
    its own EXECUTE', so a LOAD of the same address in the very next
    instruction sees the new value. Offsets 0 and 256 must not alias."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x3C); a.store(0, 300); a.load(1, 300); fw_send(a, 1)       # 3C
    a.ldi(0, 0xC3); a.store(0, 511); a.load(2, 511); fw_send(a, 2)       # C3
    a.ldi(0, 0x99); a.store(0, 0); a.ldi(1, 0); a.loadx(3, 1); fw_send(a, 3)       # 99
    a.ldi(0, 0x42); a.store(0, 255); a.ldi(1, 255); a.loadx(2, 1); fw_send(a, 2)   # 42
    a.ldi(0, 0x11); a.store(0, 256)
    a.ldi(0, 0x22); a.store(0, 0)
    a.load(1, 256); fw_send(a, 1)                                         # 11
    a.load(1, 0); fw_send(a, 1)                                           # 22
    a.ldi(3, 0x5E); a.store(3, 400); a.ldi(3, 0); a.load(3, 400); fw_send(a, 3)    # 5E
    a.halt()
    await chip.run(a)
    got = await chip.host_read_n(7)
    assert got == [0x3C, 0xC3, 0x99, 0x42, 0x11, 0x22, 0x5E], f"{[hex(x) for x in got]}"


@cocotb.test()
async def test_loadx_register_index(dut):
    """isa.md LOADX: 'read data memory into Rd, address = 512 + Rs ...
    Rs's full 8-bit range reaches the first 256 bytes of the data region'.
    Rd==Rs is allowed (1 read + 1 write of the same register)."""
    chip = await new_chip(dut)
    a = Asm()
    exp = []
    for (rd, rs, idx) in [(0, 1, 0), (0, 1, 1), (2, 1, 255), (3, 2, 0x80), (1, 1, 0x40), (0, 3, 0x7F)]:
        a.ldi(rs, idx)
        a.loadx(rd, rs)
        fw_send(a, rd)
        exp.append(DATA[idx])
    a.halt()
    await chip.run(a, data=DATA)
    got = await chip.host_read_n(len(exp))
    assert got == exp, f"LOADX results {got}, expected {exp}"


@cocotb.test()
async def test_load_writeback_no_hazard(dut):
    """architecture.md: LOAD/LOADX writeback lands at the end of the next
    instruction's FETCH_LO, 'always before that instruction's own EXECUTE
    ... Hazard-free by construction'. The loaded register is consumed by the
    very next instruction (CMP, OUT, STORE, TEST, SHIFT); and a following
    LDI to the same register wins (it writes later)."""
    chip = await new_chip(dut)
    data = list(DATA)
    data[10], data[11] = 0x5A, 0xA5
    a = Asm()
    a.ldi(2, 0x5A)
    a.load(1, 10); a.cmp(1, 2); fw_out_flag(a, 3, 0x10); fw_ack(a)        # read 0x11
    a.load(1, 11); a.out(1); fw_ack(a)                                     # A5
    a.load(1, 10); a.store(1, 20); a.load(0, 20); fw_send(a, 0)            # 5A
    a.load(1, 11); a.ldi(1, 0x33); fw_send(a, 1)                           # 33
    a.load(1, 10); a.test(1, 1); fw_out_flag(a, 3, 0x20); fw_ack(a)        # 21
    a.load(1, 11); a.shift(1, True); fw_send(a, 1)                         # 52
    a.ldi(3, 11); a.loadx(0, 3); a.out(0); fw_ack(a)                       # A5
    a.load(1, 10); a.load(2, 11); a.cmp(1, 2); fw_out_flag(a, 3, 0x30); fw_ack(a)  # 30
    fw_send(a, 1); fw_send(a, 2)                                           # 5A A5
    a.halt()
    await chip.run(a, data=data)
    got = await chip.host_read_n(10)
    assert got == [0x11, 0xA5, 0x5A, 0x33, 0x21, 0x52, 0xA5, 0x30, 0x5A, 0xA5], \
        f"{[hex(x) for x in got]}"


# ===========================================================================
# Worked idioms / protocol timing
# ===========================================================================
@cocotb.test()
async def test_uart_tx_idiom_bit_period(dut):
    """isa.md Worked idioms TX loop; protocol_timing.md: 'OUTB(3) +
    DELAY(3+N) + SHIFT(3) + LOOP(3) = 12 fixed cycles + N per bit'; UART
    115200 row: N=422, total 434, 'exact'. 0x55 sent MSB-first toggles every
    bit, so all 8 edges must be exactly 434 cycles apart."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 1, PP)
    a.ldi(1, 8)
    a.ldi(0, 0x55)
    a.label("tx")
    a.outb(0, 0, 7)
    a.delay(422)
    a.shift(0, False)
    a.loop(1, "tx")
    a.set(0, 1, KEEP)
    a.halt()
    await chip.run(a)
    await chip.clk(8 * 434 + 200)
    e = chip.pin_edges(0)
    assert e[0][1] == "1"
    bits = e[1:]
    assert [s for _, s in bits] == ["0", "1"] * 4, f"TX levels {bits}"
    gaps = {bits[i + 1][0] - bits[i][0] for i in range(len(bits) - 1)}
    assert gaps == {434}, f"bit periods {gaps}, spec 434"


@cocotb.test()
async def test_uart_rx_idiom(dut):
    """isa.md Worked idioms RX loop ('shift before capturing'): DELAY/
    SHIFT/INB/LOOP, period 12+N cycles (N=100 -> 112). The harness drives
    bits MSB-first, one per 112 cycles, phased so each INB samples mid-bit
    (margin about +-50 cycles, far more than the 2-cycle synchronizer)."""
    chip = await new_chip(dut)
    p = 112
    a = Asm()
    a.set(0, 1, PP)
    a.ldi(1, 8)
    a.ldi(0, 0)
    a.label("rx")
    a.delay(100)
    a.shift(0, False)
    a.inb(0, 1, 0)
    a.loop(1, "rx")
    a.out(0)
    a.halt()
    await chip.run(a)
    c0 = await chip.wait_drive(0, "1", 200)
    data = 0xB2
    for k in range(8):
        while chip.cycle < c0 + 55 + k * p:
            await chip.clk()
        chip.set_ext(1, (data >> (7 - k)) & 1)
    assert await chip.wait_uo(1, timeout=400) == [data]


# ===========================================================================
# XOR (opcode 19) and ADD (opcode 20) -- isa.md, added 2026-10-23
# ===========================================================================
# Spec text these tests rely on (isa.md):
#  * Register file, Resolved note: "XOR and ADD added (opcodes 19 and 20,
#    reg-reg format) ... `ADD Rd,Rs` (flag = carry out) gives increments,
#    multi-byte sums and additive checksums, and `MOV` is now `XOR Rd,Rd` +
#    `ADD Rd,Rs`".
#  * Row 19: "`Rd <= Rd ^ Rs`. Does not touch the shared flag (like
#    LOOP/SHIFT), so a flag tested before an XOR survives it ... `XOR Rd,Rd`
#    clears Rd."
#  * Row 20: "`Rd <= (Rd + Rs) mod 256`; sets the shared flag to the carry
#    out (1 iff Rd + Rs > 255), so BEQ/BNE after an ADD branch on carry ...
#    A fourth flag-writer alongside CMP/TEST-bit/WAIT. With `LDI Rx,1` it is
#    the increment the ISA lacked".
#  * Reg-reg format: `opcode(5) | Rd(2) | Rs(2) | reserved(7)`, MSB-first
#    (so Rd = word[10:9], Rs = word[8:7]).
#  * Branch format, CALL: "CALL also silently clobbers the shared flag if the
#    subroutine uses CMP/TEST-bit/WAIT/ADD internally".
# Flag observation uses fw_out_flag (BEQ = cond 01 = "if flag set").

def _others(*regs):
    return [r for r in range(4) if r not in regs]


def _emit_rr_case(a, op, i, rd, rs, x, y, pre_flag):
    """LDI operands, force the flag to pre_flag, run op, then report
    (0x10*(i%16)) | flag, Rd, and Rs (if distinct) over the OUT handshake.
    The flag is reported first: fw_send's WAITs write the flag."""
    s, t = _others(rd, rs)[:2]
    if pre_flag:
        a.cmp(s, s)                   # isa.md CMP: flag = (Rd==Rs) = 1
    else:
        a.ldi(s, 0); a.ldi(t, 1)
        a.cmp(s, t)                   # flag = 0
    a.ldi(rd, x)
    if rs != rd:
        a.ldi(rs, y)
    getattr(a, op)(rd, rs)
    fw_out_flag(a, s, 0x10 * (i % 16))
    fw_ack(a)
    fw_send(a, rd)
    if rs != rd:
        fw_send(a, rs)


def _expect_rr_case(op, i, rd, rs, x, y, pre_flag):
    if rd == rs:
        y = x
    if op == "xor":
        res, flag = ref_xor(x, y), pre_flag      # row 19: flag untouched
    else:
        res, flag = ref_add(x, y)                # row 20: flag = carry out
    out = [0x10 * (i % 16) | flag, res]
    if rs != rd:
        out.append(y)                            # Rs is only read
    return out


async def _run_rr_cases(chip, op, cases, chunk=7):
    """cases: (rd, rs, x, y, pre_flag). Returns list of mismatches."""
    fails = []
    for base in range(0, len(cases), chunk):
        part = cases[base:base + chunk]
        a = Asm()
        exp = []
        for j, c in enumerate(part):
            _emit_rr_case(a, op, base + j, *c)
            exp.append(_expect_rr_case(op, base + j, *c))
        a.halt()
        assert len(a.words()) <= 256, "harness bug: program exceeds program space"
        await chip.run(a)
        for c, e in zip(part, exp):
            got = await chip.host_read_n(len(e))
            if got != e:
                fails.append((op, c, [hex(v) for v in got], [hex(v) for v in e]))
    return fails


@cocotb.test()
async def test_xor_values(dut):
    """isa.md row 19: 'Rd <= Rd ^ Rs'; 'XOR Rd,Rd clears Rd'; 'Does not touch
    the shared flag' (pre-flag alternated, must survive -- also for a zero
    result, i.e. XOR sets no zero flag). Rs is only read (reg-reg format:
    the result goes to Rd). Edge values: all-zero, all-ones, equal values in
    different registers, complementary patterns, single top/bottom bits."""
    chip = await new_chip(dut)
    cases = [(0, 1, 0x00, 0x00, 1), (0, 1, 0xFF, 0xFF, 0), (2, 3, 0xA5, 0x5A, 1),
             (3, 2, 0xFF, 0x00, 0), (1, 0, 0x80, 0x01, 1), (0, 2, 0x0F, 0xFF, 0),
             (1, 3, 0x01, 0x01, 1), (2, 0, 0x7E, 0x81, 0), (3, 1, 0x00, 0xC3, 1),
             # Rd == Rs: 'XOR Rd,Rd clears Rd'
             (1, 1, 0xA5, None, 0), (3, 3, 0xFF, None, 1), (0, 0, 0x00, None, 1),
             (2, 2, 0x80, None, 0)]
    fails = await _run_rr_cases(chip, "xor", cases)
    assert not fails, f"XOR (op, case(rd,rs,x,y,preflag), got, expected): {fails}"


@cocotb.test()
async def test_add_values_and_carry(dut):
    """isa.md row 20: 'Rd <= (Rd + Rs) mod 256; sets the shared flag to the
    carry out (1 iff Rd + Rs > 255)'. The flag is preset to the opposite of
    the expected carry so ADD must write it in both directions (0->1 and
    1->0). Edge values: sum exactly 255 (no carry), 256 (wraps to 0 with
    carry), 510 (max), 0+0 (zero result, no carry: the flag is carry, not
    zero), and the 0x7F/0x80 sign boundary (no overflow flag). Rd == Rs
    doubles Rd (carry = old bit 7)."""
    chip = await new_chip(dut)
    raw = [(0, 1, 0x00, 0x00), (0, 1, 0xFF, 0x01), (1, 0, 0x01, 0xFF), (2, 3, 0xFF, 0xFF),
           (3, 2, 0x80, 0x80), (0, 2, 0x7F, 0x01), (1, 3, 0x7F, 0x80), (2, 1, 0x80, 0x7F),
           (3, 0, 0xFF, 0x00), (0, 3, 0x00, 0xFF), (1, 2, 0x01, 0xFE), (2, 0, 0x02, 0xFE),
           (3, 1, 0xF0, 0x0F), (0, 1, 0xF0, 0x11), (1, 0, 0x5A, 0xA5), (2, 3, 0x5A, 0xA6),
           # Rd == Rs: Rd <= 2*Rd mod 256, carry = old bit 7
           (1, 1, 0x80, None), (3, 3, 0x7F, None), (0, 0, 0xC0, None), (2, 2, 0x00, None),
           (0, 0, 0xFF, None)]
    cases = []
    for (rd, rs, x, y) in raw:
        _r, c = ref_add(x, x if rd == rs else y)
        cases.append((rd, rs, x, y, 1 - c))
    fails = await _run_rr_cases(chip, "add", cases)
    assert not fails, f"ADD (op, case(rd,rs,x,y,preflag), got, expected): {fails}"


@cocotb.test()
async def test_xor_add_register_field_matrix(dut):
    """isa.md Reg-reg format 'opcode(5) | Rd(2) | Rs(2) | reserved(7)',
    MSB-first ('remaining fields pack down from word[10:0] in the order
    shown'), and rows 19/20 write Rd only. All 16 (Rd, Rs) pairs for both
    opcodes with R0..R3 = 0x11/0x22/0x44/0x88 (disjoint bits), reading all
    four registers back: the right register is written, with the right
    value, and no other register changes."""
    chip = await new_chip(dut)
    init = [0x11, 0x22, 0x44, 0x88]
    fails = []
    for op in ("xor", "add"):
        pairs = [(rd, rs) for rd in range(4) for rs in range(4)]
        for base in (0, 8):
            a = Asm()
            exp = []
            for (rd, rs) in pairs[base:base + 8]:
                for r in range(4):
                    a.ldi(r, init[r])
                getattr(a, op)(rd, rs)
                for r in range(4):
                    fw_send(a, r)
                regs = list(init)
                regs[rd] = (ref_xor if op == "xor" else lambda p, q: ref_add(p, q)[0])(init[rd], init[rs])
                exp.append(((rd, rs), regs))
            a.halt()
            await chip.run(a)
            for (pair, regs) in exp:
                got = await chip.host_read_n(4)
                if got != regs:
                    fails.append((op.upper(), pair, [hex(v) for v in got], [hex(v) for v in regs]))
    assert not fails, f"(op, (Rd,Rs), R0..R3 got, expected): {fails}"


@cocotb.test()
async def test_xor_preserves_tested_flag_idiom(dut):
    """isa.md row 19: 'a flag tested before an XOR survives it -- the shape a
    bitwise CRC loop needs (TEST-bit the bit, XOR the polynomial in, branch
    on the earlier test)'. Both flag polarities, with XOR results that are
    zero and nonzero, and a run of several XORs."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x80); a.ldi(1, 0x80); a.ldi(2, 0x01)
    a.test(0, 7)                 # flag 1
    a.xor(0, 1)                  # result 0
    fw_out_flag(a, 3, 0x10)      # 0x11
    a.test(0, 7)                 # R0 = 0 -> flag 0
    a.xor(0, 2)                  # result 0x01 (nonzero)
    a.xor(1, 1)                  # result 0
    a.xor(2, 0)                  # R2 = 0x01 ^ 0x01 = 0
    fw_out_flag(a, 3, 0x20)      # 0x20
    a.test(0, 0)                 # R0 = 0x01 -> flag 1
    a.xor(0, 0)
    a.xor(0, 0)
    fw_out_flag(a, 3, 0x30)      # 0x31
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(3) == [0x11, 0x20, 0x31]


@cocotb.test()
async def test_add_flag_shared_with_other_writers(dut):
    """isa.md: ADD is 'A fourth flag-writer alongside CMP/TEST-bit/WAIT';
    CMP row: 'one flag register, last write wins'; WAIT row: 'Every WAIT
    writes the shared flag on exit ... 0 if the pin condition was met, 1 if
    it timed out'. LOOP/SHIFT/XOR 'locked to not touch the flag' (Branch
    format CALL notes), so a carry survives them; LDI/OUT/STORE/LOAD are not
    in the named writer set (LOOP row: 'keeps the set of flag-writers small
    and named ... not any instruction')."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xFF); a.ldi(1, 0x01); a.ldi(2, 0x00)
    # ADD carry then CMP unequal -> 0
    a.ldi(3, 0xFF); a.add(3, 1); a.cmp(0, 1); fw_out_flag(a, 3, 0x10)        # 0x10
    # CMP equal then ADD no carry -> 0
    a.cmp(0, 0); a.ldi(3, 0x10); a.add(3, 1); fw_out_flag(a, 3, 0x20)        # 0x20
    # TEST bit=1 then ADD no carry -> 0
    a.test(0, 3); a.ldi(3, 0x00); a.add(3, 2); fw_out_flag(a, 3, 0x30)       # 0x30
    # ADD carry then TEST bit=0 -> 0
    a.ldi(3, 0x80); a.add(3, 3); a.test(2, 0); fw_out_flag(a, 3, 0x40)       # 0x40
    # CMP unequal then ADD carry -> 1
    a.cmp(0, 1); a.ldi(3, 0x01); a.add(3, 0); fw_out_flag(a, 3, 0x50)        # 0x51
    # WAIT timeout (pin 2 low) -> 1, then ADD no carry -> 0
    a.wait(2, 1, 5, 0); a.ldi(3, 0x01); a.add(3, 1); fw_out_flag(a, 3, 0x60)  # 0x60
    # ADD carry -> 1, then WAIT met (pin 7 high) -> 0
    a.ldi(3, 0xFF); a.add(3, 0); a.wait(7, 1, 5, 0); fw_out_flag(a, 3, 0x70)  # 0x70
    # WAIT met -> 0, then ADD carry -> 1
    a.wait(7, 1); a.ldi(3, 0xFF); a.add(3, 0); fw_out_flag(a, 3, 0x80)       # 0x81
    # ADD carry survives XOR, SHIFT, LOOP (falls through), LDI, OUT, STORE, LOAD
    a.ldi(3, 0xFF); a.add(3, 1)
    a.xor(3, 0); a.shift(3, False); a.ldi(2, 1); a.loop(2, "far1"); a.ldi(2, 0)
    a.out(2); a.store(0, 3); a.load(2, 3)
    fw_out_flag(a, 3, 0x90)                                                    # 0x91
    # ADD no-carry (0) survives the same instructions
    a.ldi(3, 0x01); a.add(3, 1)
    a.xor(3, 0); a.shift(3, True); a.ldi(2, 1); a.loop(2, "far1"); a.ldi(2, 0)
    a.out(2); a.store(0, 3); a.load(2, 3)
    fw_out_flag(a, 3, 0xA0)                                                    # 0xA0
    a.halt()
    a.label("far1")
    a.ldi(0, 0xEE); a.out(0); a.halt()
    await chip.run(a, ext={7: 1})
    exp = [0x10, 0x20, 0x30, 0x40, 0x51, 0x60, 0x70, 0x81, 0x00, 0x91, 0x00, 0xA0]
    # (uo_hist compresses repeats; each 'OUT R2' of 0 shows as one 0x00)
    hist = await chip.wait_uo(len(exp), timeout=4000)
    assert hist == exp, f"flag sequence {[hex(v) if isinstance(v, int) else v for v in hist]}"


@cocotb.test()
async def test_call_flag_clobber_add_not_xor(dut):
    """isa.md Branch format: 'CALL also silently clobbers the shared flag if
    the subroutine uses CMP/TEST-bit/WAIT/ADD internally ... BEQ branches on
    that result, not the one the caller set up'; 'now that LOOP/SHIFT/XOR are
    locked to not touch the flag'. TEST-bit sets flag 1; a subroutine doing a
    carry-free ADD returns flag 0; one doing only XORs returns flag 1; one
    doing a carrying ADD after the caller set flag 0 returns 1."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x80); a.ldi(1, 0x01)
    a.test(0, 7); a.call("s_add"); fw_out_flag(a, 3, 0x10)     # 0x10 (clobbered)
    a.test(0, 7); a.call("s_xor"); fw_out_flag(a, 3, 0x20)     # 0x21 (preserved)
    a.test(0, 0); a.call("s_addc"); fw_out_flag(a, 3, 0x30)    # 0x31 (clobbered)
    a.halt()
    a.label("s_add")
    a.ldi(2, 0x01); a.add(2, 1); a.ret()
    a.label("s_xor")
    a.ldi(2, 0xFF); a.xor(2, 2); a.xor(2, 0); a.ret()
    a.label("s_addc")
    a.ldi(2, 0xFF); a.add(2, 1); a.ret()
    await chip.run(a)
    assert await chip.wait_uo(3) == [0x10, 0x21, 0x31]


@cocotb.test()
async def test_add_increment_wraps_once_in_256(dut):
    """isa.md row 20: 'With LDI Rx,1 it is the increment the ISA lacked';
    'mod 256' and 'carry out (1 iff Rd + Rs > 255)'. 256 increments from 0
    (LOOP with Rd=0 runs the body 256 times, LOOP row) must bring R0 back
    to 0 with exactly one carry, on the 256th increment (0xFF -> 0x00).
    The carry path records the LOOP counter: on the 256th body pass it is 1
    (entered 0, the LOOP row says 'writes 255 and branches', so pass k sees
    (1 - k) mod 256)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0); a.ldi(1, 1); a.ldi(2, 0); a.ldi(3, 0)
    a.store(3, 0)                     # carry-position record, starts 0
    a.label("body")
    a.add(0, 1)
    a.bne("nc")                       # cond 10: flag clear -> no carry
    a.add(3, 1)                       # carry count
    a.store(2, 0)                     # LOOP counter at the carry
    a.label("nc")
    a.loop(2, "body")
    fw_send(a, 0)
    fw_send(a, 3)
    a.load(2, 0)
    fw_send(a, 2)
    a.halt()
    await chip.run(a)
    got = await chip.host_read_n(3, timeout=40000)
    assert got == [0x00, 0x01, 0x01], f"(R0 after 256 incs, carries, counter at carry) = {got}"


@cocotb.test()
async def test_add_multibyte_sum(dut):
    """isa.md Resolved note / row 20: ADD 'gives increments, multi-byte sums
    and additive checksums'; 'BEQ/BNE after an ADD branch on carry'. A 16-bit
    sum of data bytes (R1:R0) propagates each carry with BNE + ADD R1,1.
    Bytes come from the data region preloaded at boot (isa.md Data memory)."""
    chip = await new_chip(dut)
    msg = [0xFF, 0xFF, 0x01, 0x80, 0x80, 0x7F, 0x00, 0xFE, 0x02, 0xFF, 0x01, 0xFF]
    data = list(DATA)
    data[:len(msg)] = msg
    a = Asm()
    a.ldi(0, 0); a.ldi(1, 0); a.ldi(3, 1)
    for k in range(len(msg)):
        a.load(2, k)
        a.add(0, 2)
        n = a.fresh()
        a.bne(n)
        a.add(1, 3)
        a.label(n)
    fw_send(a, 0)
    fw_send(a, 1)
    a.halt()
    await chip.run(a, data=data)
    s = sum(msg)
    got = await chip.host_read_n(2)
    assert got == [s & 0xFF, (s >> 8) & 0xFF], f"16-bit sum {got}, expected {s:#06x}"


@cocotb.test()
async def test_mov_idiom_xor_then_add(dut):
    """isa.md Register file Resolved note: 'MOV is now XOR Rd,Rd + ADD Rd,Rs
    (2 instructions, no memory round trip)'. Rd ends equal to Rs, Rs is
    unchanged, and (row 20) the flag is the carry of 0 + Rs, i.e. 0 -- even
    if it was 1 before."""
    chip = await new_chip(dut)
    a = Asm()
    exp = []
    for i, (rd, rs, v) in enumerate([(0, 1, 0xA5), (2, 3, 0xFF), (3, 0, 0x80), (1, 2, 0x00)]):
        s = _others(rd, rs)[0]
        a.ldi(rd, 0x5C)
        a.ldi(rs, v)
        a.cmp(s, s)                   # flag 1
        a.xor(rd, rd)
        a.add(rd, rs)
        fw_out_flag(a, s, 0x10 * (i + 1))
        fw_ack(a)
        fw_send(a, rd)
        fw_send(a, rs)
        exp += [0x10 * (i + 1), v, v]
    a.halt()
    await chip.run(a)
    got = await chip.host_read_n(len(exp))
    assert got == exp, f"MOV idiom {[hex(x) for x in got]}, expected {[hex(x) for x in exp]}"


MSG = list(b"123456789")


@cocotb.test()
async def test_crc8_bitwise_idiom(dut):
    """isa.md row 19: XOR 'makes table-driven and bitwise CRC direct'; the
    bitwise shape it names: 'TEST-bit the bit, XOR the polynomial in, branch
    on the earlier test'. CRC-8 (poly 0x07, MSB-first) over "123456789"
    (check value 0xF4), reporting the running CRC after each byte. Relies on
    SHIFT left with 0 fill (SHIFT row), XOR not touching the flag, and
    LOOP's count."""
    chip = await new_chip(dut)
    data = list(DATA)
    data[:len(MSG)] = MSG
    a = Asm()
    a.ldi(0, 0)                       # crc
    a.ldi(2, 0x07)                    # polynomial
    for k in range(len(MSG)):
        a.load(1, k)
        a.xor(0, 1)
        a.ldi(3, 8)
        top, keep = a.fresh(), a.fresh()
        a.label(top)
        a.test(0, 7)                  # flag = msb
        a.shift(0, False)
        a.xor(0, 2)                   # tentatively XOR the polynomial in
        a.beq(keep)                   # msb was 1: keep it
        a.xor(0, 2)                   # msb was 0: undo
        a.label(keep)
        a.loop(3, top)
        fw_send(a, 0)
    a.halt()
    assert len(a.words()) <= 256
    await chip.run(a, data=data)
    exp = [crc8(MSG[:k + 1]) for k in range(len(MSG))]
    assert exp[-1] == 0xF4
    got = await chip.host_read_n(len(MSG))
    assert got == exp, f"running CRC-8 {[hex(x) for x in got]}, expected {[hex(x) for x in exp]}"


@cocotb.test()
async def test_crc8_table_driven_idiom(dut):
    """isa.md Register file CRC note: 'Table-driven CRC needs crc ^ byte to
    index the table'; Resolved note: 'XOR Rd,Rs makes table-driven and
    bitwise CRC direct'; LOADX: 'address = 512 + Rs ... the first 256 bytes
    of the data region' (Data memory: 'a clean fit for a standard 256-entry
    byte-wide CRC lookup table'), preloaded through the boot stream. The
    message sits at data offset 256+ (LOAD's fixed-address range). The LOADX
    reading the XOR result in the very next instruction also checks that
    XOR's write is visible immediately (no trailing writeback is stated for
    it, unlike LOAD/LOADX)."""
    chip = await new_chip(dut)
    data = crc8_table() + MSG + [0] * (256 - len(MSG))
    a = Asm()
    a.ldi(0, 0)
    for k in range(len(MSG)):
        a.load(1, 256 + k)
        a.xor(1, 0)                   # index = byte ^ crc
        a.loadx(0, 1)                 # crc = T[index]
        fw_send(a, 0)
    a.halt()
    await chip.run(a, data=data)
    exp = [crc8(MSG[:k + 1]) for k in range(len(MSG))]
    got = await chip.host_read_n(len(MSG))
    assert got == exp, f"table CRC-8 {[hex(x) for x in got]}, expected {[hex(x) for x in exp]}"


@cocotb.test()
async def test_xor_add_result_visible_to_next_instruction(dut):
    """architecture.md: 'Uniform 3 cycles/instruction'; the only stated
    trailing writeback is LOAD/LOADX's ('LOAD/LOADX are the one case where
    that distinction matters').
    ASSUMPTION: XOR/ADD, as register ops not named there, complete within
    their own EXECUTE, so the very next instruction (OUT, CMP, STORE, TEST,
    OUTB, SHIFT, another XOR/ADD, LOADX) reads the new value, and a BEQ right
    after ADD sees the new carry."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP); a.delay(10)
    a.ldi(0, 0x0F); a.ldi(1, 0xF0); a.ldi(2, 0x01)
    a.xor(0, 1); a.out(0); fw_ack(a)                            # FF
    a.ldi(3, 0)
    a.add(0, 2); a.cmp(0, 3); fw_out_flag(a, 3, 0x10); fw_ack(a)  # R0=0==R3(0)->0x11
    a.ldi(3, 0)
    a.add(1, 1); a.store(1, 9); a.load(3, 9); fw_send(a, 3)     # E0
    a.xor(1, 2); a.test(1, 0); fw_out_flag(a, 3, 0x20); fw_ack(a)  # E1 bit0=1 -> 0x21
    a.ldi(3, 0x7F); a.add(3, 2); a.outb(3, 0, 7); a.delay(20)   # 0x80 -> pin0 = 1
    a.add(3, 3); a.shift(3, True); a.add(3, 2); a.xor(3, 2); fw_send(a, 3)  # 00 ->00->01->00
    a.ldi(3, 0xFF); a.add(3, 2); a.beq("c"); a.ldi(3, 0xEE)
    a.label("c")
    fw_send(a, 3)                                               # 00 (carry taken)
    a.ldi(3, 0x10); a.ldi(2, 0x05); a.add(3, 2); a.loadx(1, 3); fw_send(a, 1)  # DATA[0x15]
    a.halt()
    await chip.run(a, data=DATA)
    got = await chip.host_read_n(7)
    assert chip.pin_hist(0)[-1] == "1", f"OUTB after ADD: pin0 {chip.pin_hist(0)}"
    assert got == [0xFF, 0x11, 0xE0, 0x21, 0x00, 0x00, DATA[0x15]], f"{[hex(x) for x in got]}"


@cocotb.test()
async def test_xor_add_reserved_field_ignored(dut):
    """isa.md Reg-reg format: 'opcode(5) | Rd(2) | Rs(2) | reserved(7)';
    'The low 7 bits are reserved and ignored on decode: any value executes
    exactly like 0'. XOR/ADD with reserved = 0x7F/0x55/0x2A give the same
    results and flag as with 0, and the pins are untouched. (Earlier passes
    marked this AMBIGUOUS; the updated isa.md settles it.)"""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0xC3); a.ldi(1, 0x3C); a.ldi(2, 0x80)
    a.xor(0, 1, 0x7F); fw_send(a, 0)                            # FF
    a.cmp(3, 3)                                                 # flag 1
    a.xor(1, 1, 0x55); fw_out_flag(a, 3, 0x10); fw_ack(a)       # 0x11 (untouched)
    fw_send(a, 1)                                               # 00
    a.add(2, 2, 0x7F); fw_out_flag(a, 3, 0x20); fw_ack(a)       # 0x80+0x80 -> carry 0x21
    fw_send(a, 2)                                               # 00
    a.ldi(2, 0x40); a.add(2, 0, 0x2A); fw_out_flag(a, 3, 0x30); fw_ack(a)  # 0x40+0xFF=0x13F -> 0x31
    fw_send(a, 2)                                               # 3F
    a.halt()
    await chip.run(a)
    got = await chip.host_read_n(7)
    assert got == [0xFF, 0x11, 0x00, 0x21, 0x00, 0x31, 0x3F], f"{[hex(x) for x in got]}"
    for p in (0, 1, 2, 3, 7):
        assert chip.pin_hist(p, 1) == ["Z"], f"XOR/ADD with reserved bits touched uio[{p}]"


# ===========================================================================
# Serial engine: SCFG / STX / SRX / SRD (isa.md rows 21-24,
# docs/serial_engine.md, added 2026-11-04)
# ===========================================================================
# Spec text these tests rely on (serial_engine.md unless noted):
#  * Pins: 'The engine uses protocol pins 0 and 1 only.' Receive 'reads one
#    pin (rx_pin: 0 or 1), synchronized by the same 2-flop path'; transmit
#    'drives pin 0 with the line level. In diff mode it also drives pin 1
#    with the opposite level ... While it transmits the engine owns the pins
#    it drives: they are push-pull ... When the packet is over the pins go
#    back to their sticky SET mode and value.'
#  * The SCFG register table (k 0-8, command 15); 'Registers reset to 0'.
#  * Bit stuffing in line levels; transmit end sequence; 'Every bit lasts
#    exactly P clocks. Receive is off from the first transmitted bit until
#    the line is idle again.'
#  * Receive sampling, SRX outcomes and timeout encoding, SRD table.
# The reference encoder/decoder is spec_helpers.ser_tx_bits/ser_rx_decode,
# written from that text and self-tested (python3 spec_helpers.py).
#
# Harness conventions: pins 0/1 are left in input mode by the firmware unless
# a test says otherwise, so the engine's drive is visible as Z -> driven ->
# Z, and the harness can drive receive waveforms on them. Protocol pin 2
# (MK) and 3 are firmware markers, pin 7 is a harness->firmware 'go' input.
# Most firmware spins rather than HALTs after queueing bytes; HALT's effect
# on the engine ('HALT stops the CPU, not the engine') has its own test.

from spec_helpers import (SerCfg, USB_CFG, CAN_CFG, ser_tx_bits,  # noqa: E402
                          ser_rx_decode, ser_rx_summary, bits_to_wave,
                          rx_wave_robust, crc_of_data, crc_field_bits,
                          usb_stuff_error_wave)

MK = 2      # firmware marker pin
MK2 = 3     # second marker pin
GO7 = 7     # harness -> firmware 'go' pin
J = (0, 1)  # USB idle (serial_engine.md: 'idle (J) is D+ low'; D- the opposite)
K_ = (1, 0)


def fw_ser_config(a, cfg):
    """SCFG every register k = 0-8 (k = 4 last). Registers rotate R0..R3 as
    the source (isa.md SCFG row: 'Rd is the *source*, as for STORE')."""
    for i, (k, v) in enumerate(cfg.regs()):
        r = i % 4
        a.ldi(r, v)
        a.scfg(r, k)


def fw_store_flag(a, scratch, off):
    """data[off] = flag (LDI/STORE do not touch it; BNE = cond 10)."""
    s = a.fresh()
    a.ldi(scratch, 0)
    a.bne(s)
    a.ldi(scratch, 1)
    a.label(s)
    a.store(scratch, off)


def fw_report(a, n, base=0):
    """Send data[base .. base+n-1] to the host, one OUT handshake each."""
    a.ldi(1, base)
    a.ldi(2, n)
    a.ldi(3, 1)
    t = a.fresh()
    a.label(t)
    a.loadx(0, 1)
    fw_send(a, 0)
    a.add(1, 3)
    a.loop(2, t)


def fw_rx_collect(a, nmax, base, cnt, done_hook=None):
    """Unrolled SRX loop: data[base+i] = byte i until SRX returns flag 1
    (isa.md SRX row: byte -> flag 0; end of packet or timeout -> flag 1);
    data[cnt] = number of bytes. Uses R0, R1."""
    done = a.fresh()
    for i in range(nmax):
        a.ldi(1, i)
        a.srx(0)
        a.beq(done)
        a.store(0, base + i)
    a.ldi(1, nmax)
    a.label(done)
    if done_hook:
        done_hook(a)
    a.store(1, cnt)


def fw_drain(a):
    """SRX until flag 1 (the end of the packet)."""
    t = a.fresh()
    a.label(t)
    a.srx(0)
    a.bne(t)


def fw_spin(a):
    t = a.fresh()
    a.label(t)
    a.jmp(t)


def drive_trace(chip, b, c0, n):
    """Per-cycle drive state of uio[b] for cycles c0 .. c0+n-1."""
    segs = chip.pin_segments(b)
    out, i, cur = [], 0, segs[0][1]
    for c in range(c0, c0 + n):
        while i < len(segs) and segs[i][0] <= c:
            cur = segs[i][1]
            i += 1
        out.append(cur)
    return out


def expected_trace(bits, P, p1_when_undriven):
    exp = []
    for (p0, p1) in bits:
        exp += [(str(p0), p1_when_undriven if p1 is None else str(p1))] * P
    return exp


async def tx_capture(chip, pre, n_cycles, timeout=6000):
    """Wait for pins 0/1 to reach `pre` (their SET state), then for the
    first change (the first transmitted bit); clock n_cycles more. Returns
    the start cycle t0."""
    st = lambda: (chip.drive(0), chip.drive(1))  # noqa: E731
    await chip.wait_until(lambda: st() == pre, timeout, f"pins 0/1 at {pre}")
    t0 = await chip.wait_until(lambda: st() != pre, timeout, "first transmitted bit")
    await chip.clk(n_cycles)
    return t0


def tx_mismatch(chip, t0, exp, post, tail, P):
    got = list(zip(drive_trace(chip, 0, t0, len(exp) + tail),
                   drive_trace(chip, 1, t0, len(exp) + tail)))
    full = exp + [post] * tail
    for i, (g, e) in enumerate(zip(got, full)):
        if g != e:
            where = (f"bit {i // P} phase {i % P}" if i < len(exp)
                     else f"{i - len(exp)} cycles after the last bit time")
            return (f"(p0,p1) at t0+{i} ({where}): got {g}, spec {e}; "
                    f"got around: {got[max(0, i - 3):i + 4]}")
    return None


async def play_wave(chip, wave):
    """Drive pins 0/1 (outside world) one level pair per clock."""
    prev = None
    for lv in wave:
        if lv != prev:
            chip.set_ext(0, lv[0])
            chip.set_ext(1, lv[1])
            prev = lv
        await chip.clk()


def usb_packet_bytes(data):
    """What the receiver should deliver for a good USB packet sent with the
    doc's settings: every data byte, then the 16 CRC field bits as 2 bytes
    ('Every 8 data bits make a byte')."""
    f = crc_field_bits(USB_CFG, crc_of_data(USB_CFG, data))
    return list(data) + [sum(f[i] << i for i in range(8)), sum(f[8 + i] << i for i in range(8))]


# ----------------------------------------------------------------- transmit
@cocotb.test()
async def test_ser_tx_nrz_bit_period_exact(dut):
    """serial_engine.md: STX 'Queues Rs for transmission, LSB first'; 'Every
    bit lasts exactly P clocks'; P = k1[3:0]:k0 ('P = 2-4095'); 'Transmit
    drives pin 0 with the line level' (pin 1 only 'In diff mode'); 'Then it
    releases the pins' and they go back to their SET state (here input).
    P = 2 (minimum; byte time 16 clocks, so STX must also keep up), 7, 261
    (needs the high nibble) and 4095 (maximum). Back-to-back STXs make one
    contiguous packet ('A packet starts when a byte is queued with the
    engine idle, and ends when the engine runs out of bytes').
    ASSUMPTION: with nrzi = 0 the line level is the data bit (1 = high)."""
    chip = await new_chip(dut)
    fails = []
    for P, data in ((2, [0xA5, 0x0F, 0x3C]), (7, [0x96, 0x01]), (261, [0x5A]), (4095, [0xC9])):
        cfg = SerCfg(P=P, S=P // 2)
        a = Asm()
        fw_ser_config(a, cfg)
        for i, b in enumerate(data):
            a.ldi(i % 4, b)
            a.stx(i % 4)
        fw_spin(a)
        bits, _ = ser_tx_bits(cfg, data)
        exp = expected_trace(bits, P, "Z")
        await chip.run(a)
        t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
        m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, P)
        if m:
            fails.append((P, m))
    assert not fails, f"NRZ transmit (P, first mismatch): {fails}"


@cocotb.test()
async def test_ser_tx_usb_waveform(dut):
    """The doc's USB low-speed settings: NRZI ('data 0 = level change'),
    diff (pin 1 'the opposite level (USB D+/D-)'), stuffing K = 7 ('a 0
    after six 1s is K = 7 in line levels'), CRC16 poly 0x8005 from all ones
    over bytes 2 onward ('USB: SYNC and PID excluded, crc_start = 2'), sent
    'most significant first, each inverted if crc_inv, stuffed like data',
    then '2 bit times of SE0 and 1 of idle', then the pins are released.
    Payload with 0xFF/0x7F/0xFE forces stuff bits mid-packet. Exact, cycle
    by cycle, against the reference encoder; P = 33."""
    chip = await new_chip(dut)
    data = [0x80, 0xC3, 0xFF, 0x00, 0xFE, 0x7F, 0x01]
    bits, info = ser_tx_bits(USB_CFG, data)
    assert info["stuff"] and not info["crc_tail_stuff"]
    a = Asm()
    fw_ser_config(a, USB_CFG)
    for i, b in enumerate(data):
        a.ldi(i % 4, b)
        a.stx(i % 4)
    fw_spin(a)
    await chip.run(a, ext={1: 1})
    exp = expected_trace(bits, 33, "Z")
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 150)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 150, 33)
    assert m is None, f"USB transmit waveform: {m}"
    # the end, spelled out: SE0, SE0, J, then released
    tail = exp[-3 * 33:]
    assert tail == [("0", "0")] * 66 + [("0", "1")] * 33


@cocotb.test()
async def test_ser_tx_stuff_bit_before_eop(dut):
    """serial_engine.md end of packet: '1. a stuff bit, if the last bits
    leave one due; ... 3. in se0 mode, 2 bit times of SE0 and 1 of idle'.
    USB settings without CRC, bytes [0x80, 0xFC]: SYNC ends K K; 0xFC (LSB
    first 0,0,1,1,1,1,1,1) gives J K then six 1s at K -- seven equal levels
    on the last data bit, so a stuff bit (J) is due before SE0. Expected
    D+ levels hand-derived: 10101011 01111111 0, then SE0 SE0 J."""
    chip = await new_chip(dut)
    cfg = USB_CFG.but(crc_tx=0)
    a = Asm()
    fw_ser_config(a, cfg)
    a.ldi(0, 0x80); a.stx(0)
    a.ldi(1, 0xFC); a.stx(1)
    fw_spin(a)
    dp = "10101011" + "01111111" + "0"
    bits = [(int(c), 1 - int(c)) for c in dp] + [(0, 0), (0, 0), (0, 1)]
    assert bits == ser_tx_bits(cfg, [0x80, 0xFC])[0]
    exp = expected_trace(bits, 33, "Z")
    await chip.run(a, ext={1: 1})
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, 33)
    assert m is None, f"stuff bit before EOP: {m}"


@cocotb.test()
async def test_ser_tx_stuff_after_crc_before_eop(dut):
    """serial_engine.md end of packet: '1. the CRC, if crc_tx ... stuffed
    like data; 2. a stuff bit, if the last bits (data or CRC) leave one
    due; 3. in se0 mode, 2 bit times of SE0 and 1 of idle'. Payload [0x80,
    0xC3, 0x00, 0xB9] (found by search) makes the inverted CRC16 end with
    seven equal levels, so a stuff bit comes between the CRC and the SE0.
    (Pass 4 had this AMBIGUOUS; the updated list order settles it.)"""
    chip = await new_chip(dut)
    data = [0x80, 0xC3, 0x00, 0xB9]
    bits, info = ser_tx_bits(USB_CFG, data)
    assert info["crc_tail_stuff"]
    a = Asm()
    fw_ser_config(a, USB_CFG)
    for i, b in enumerate(data):
        a.ldi(i % 4, b)
        a.stx(i % 4)
    fw_spin(a)
    await chip.run(a, ext={1: 1})
    exp = expected_trace(bits, 33, "Z")
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, 33)
    assert m is None, f"stuff after the CRC field: {m}"


@cocotb.test()
async def test_ser_tx_can_like_stuffing(dut):
    """serial_engine.md: 'CAN's "the complement after five equal bits" is
    K = 5'; stuffing 'in line levels'; a stuff bit 'carries no data and is
    not in the CRC'. NRZ, idle 1, K = 5, CRC-15 (width field 14, poly
    0x4599, start 0, init 0), no diff (pin 1 untouched), no SE0 (released
    right after the CRC). The payload makes stuff bits that start the next
    run (00000 s1 1111 -> s0) and long runs on both levels."""
    chip = await new_chip(dut)
    cfg = CAN_CFG
    data = [0x00, 0xFF, 0x00, 0xE0, 0x01, 0xF8, 0x3F]
    bits, info = ser_tx_bits(cfg, data)
    assert len(info["stuff"]) >= 8 and not info["crc_tail_stuff"]
    a = Asm()
    fw_ser_config(a, cfg)
    for i, b in enumerate(data):
        a.ldi(i % 4, b)
        a.stx(i % 4)
    fw_spin(a)
    await chip.run(a)
    exp = expected_trace(bits, cfg.P, "Z")
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, cfg.P)
    assert m is None, f"CAN-like transmit: {m}"


@cocotb.test()
async def test_ser_tx_crc_settings(dut):
    """serial_engine.md k = 4 bits 5/6 (crc_tx, crc_inv), k = 5 bits 7:4
    ('CRC width - 1 (width 1-16)'), k = 6/7 (polynomial), k = 8 (crc_start
    0-15, crc_ones); 'The CRC covers the data bits of bytes crc_start
    onward'. One packet per setting, exact waveform:
    CRC-8 from byte 1; a 5-bit all-ones inverted CRC (USB CRC5 shape);
    CRC-16/0x1021 with NRZI; width 1 (parity); crc_tx = 0 with a CRC set up
    (nothing appended); and 'A crc_start past the end of the packet leaves
    the CRC at its starting value' (all ones, inverted: 8 zeros)."""
    chip = await new_chip(dut)
    cases = [
        ("crc8 from byte 1", SerCfg(P=5, S=2, crc_tx=1, width=8, poly=0x07, crc_start=1),
         [0x81, 0x31, 0x32, 0x33]),
        ("crc5 ones inv", SerCfg(P=4, S=2, crc_tx=1, crc_inv=1, width=5, poly=0x05, crc_ones=1),
         [0x81, 0x5A]),
        ("crc16 0x1021 nrzi", SerCfg(P=3, S=1, nrzi=1, crc_tx=1, width=16, poly=0x1021),
         [0x02, 0x80, 0x55]),
        ("width 1", SerCfg(P=3, S=1, crc_tx=1, width=1, poly=1), [0x07, 0x01]),
        ("crc_tx off", SerCfg(P=3, S=1, crc_tx=0, crc_inv=1, width=8, poly=0x07), [0x5A]),
        ("crc_start past end", SerCfg(P=3, S=1, crc_tx=1, crc_inv=1, crc_ones=1, width=8,
                                      poly=0x07, crc_start=3), [0x11, 0x22]),
    ]
    fails = []
    for name, cfg, data in cases:
        bits, info = ser_tx_bits(cfg, data)
        a = Asm()
        fw_ser_config(a, cfg)
        for i, b in enumerate(data):
            a.ldi(i % 4, b)
            a.stx(i % 4)
        fw_spin(a)
        await chip.run(a)
        exp = expected_trace(bits, cfg.P, "Z")
        t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 60)
        m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 60, cfg.P)
        if m:
            fails.append((name, hex(info["crc"]), m))
    assert not fails, f"CRC settings (name, model CRC, mismatch): {fails}"


@cocotb.test()
async def test_ser_tx_owns_pins_then_restores_set_state(dut):
    """serial_engine.md Pins: 'While it transmits the engine owns the pins
    it drives: they are push-pull and follow the engine, whatever SET/OUTB
    last did to them. When the packet is over the pins go back to their
    sticky SET mode and value.' Pin 0 is SET push-pull 0, pin 1 open-drain
    released (Z, pulled up). During the packet pin 1 is driven push-pull
    (both levels, not released on 1). Mid-packet the firmware does SET p0
    KEEP 1 and OUTB p1 <- 0: no effect while the engine owns the pins;
    afterwards pin 0 drives 1 (push-pull) and pin 1 drives 0 (open-drain
    low)."""
    chip = await new_chip(dut)
    cfg = USB_CFG.but(crc_tx=0)
    data = [0x80, 0xD2, 0x5A]
    a = Asm()
    a.set(0, 0, PP)
    a.set(1, 1, OD)
    fw_ser_config(a, cfg)
    for i, b in enumerate(data):
        a.ldi(i % 4, b)
        a.stx(i % 4)
    a.delay(100)
    a.set(0, 1, KEEP)
    a.ldi(3, 0)
    a.outb(3, 1, 0)
    fw_spin(a)
    bits, _ = ser_tx_bits(cfg, data)
    exp = expected_trace(bits, 33, "Z")
    await chip.run(a, ext={1: 1})
    t0 = await tx_capture(chip, ("0", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("1", "0"), 100, 33)
    assert m is None, f"pin ownership / restore: {m}"


@cocotb.test()
async def test_ser_stx_blocks_while_slot_full(dut):
    """serial_engine.md STX: 'The engine holds one byte waiting plus the one
    shifting out ... STX blocks while the waiting slot is full.' (isa.md
    STX row: 'Blocks (like WAIT, holding EXECUTE)'.) NRZ, P = 33, no stuffing
    or CRC: four STXs back to back. STX 1 and 2 do not wait a byte time;
    STX 3 waits until byte 1 has gone (about 8P after the first bit); STX 4
    waits exactly one more byte time (8P) after STX 3. The four bytes go
    out as one contiguous 32-bit packet.
    ASSUMPTION: the waiting slot frees at the same point of every byte, so
    the STX3 -> STX4 unblock distance is exactly 8P; 'not a byte time' for
    STX 1-2 is bounded as < 6 + P."""
    chip = await new_chip(dut)
    P = 33
    cfg = SerCfg(P=P, S=16)
    data = [0x35, 0xCA, 0x0F, 0xF1]
    a = Asm()
    a.set(MK, 0, PP)
    a.set(MK2, 0, PP)
    fw_ser_config(a, cfg)
    for i, b in enumerate(data):
        a.ldi(i, b)
    a.set(MK2, 1, KEEP)
    a.stx(0)
    a.stx(1)
    a.set(MK2, 0, KEEP)
    a.stx(2)
    a.set(MK, 1, KEEP)
    a.stx(3)
    a.set(MK, 0, KEEP)
    fw_spin(a)
    bits, _ = ser_tx_bits(cfg, data)
    exp = expected_trace(bits, P, "Z")
    await chip.run(a)
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, P)
    assert m is None, f"4 queued bytes not one contiguous packet: {m}"
    e2 = chip.pin_edges(MK2)
    e1 = chip.pin_edges(MK)
    r2 = [c for c, s in e2 if s == "1"][-1]
    f2 = [c for c, s in e2 if s == "0" and c > r2][0]
    assert f2 - r2 < 6 + P, f"STX 1-2 took {f2 - r2 - 3} cycles: the waiting slot was not free"
    r1 = [c for c, s in e1 if s == "1"][-1]
    f1 = [c for c, s in e1 if s == "0" and c > r1][0]
    assert 6 * P <= r1 - t0 <= 8 * P + 12, \
        f"STX 3 unblocked {r1 - t0} cycles after the first bit; spec: when byte 1 leaves (~{8 * P})"
    assert f1 - r1 == 8 * P, f"STX 4 unblocked {f1 - r1} cycles after STX 3; spec one byte time {8 * P}"


@cocotb.test()
async def test_ser_tx_whole_byte_time_then_separate_packet(dut):
    """serial_engine.md: 'firmware has a whole byte time to queue the next';
    a packet 'ends when the engine runs out of bytes'. Byte 2 queued 6 bit
    times after byte 1 still continues the same packet (16 contiguous
    bits); byte 3, queued long after the first packet ended, starts a new
    packet (pins released in between). NRZ, P = 33."""
    chip = await new_chip(dut)
    P = 33
    cfg = SerCfg(P=P, S=16)
    a = Asm()
    fw_ser_config(a, cfg)
    a.ldi(0, 0x69); a.ldi(1, 0x96); a.ldi(2, 0xB3)
    a.stx(0)
    a.delay(6 * P)
    a.stx(1)
    a.delay(42, 1)                    # 1344 clocks: packet 1 (528) is long over
    a.stx(2)
    fw_spin(a)
    b1, _ = ser_tx_bits(cfg, [0x69, 0x96])
    b2, _ = ser_tx_bits(cfg, [0xB3])
    e1 = expected_trace(b1, P, "Z")
    await chip.run(a)
    t0 = await tx_capture(chip, ("Z", "Z"), len(e1) + 20)
    m = tx_mismatch(chip, t0, e1, ("Z", "Z"), 20, P)
    assert m is None, f"byte queued within a byte time did not continue the packet: {m}"
    e2 = expected_trace(b2, P, "Z")
    t1 = await tx_capture(chip, ("Z", "Z"), len(e2) + 50)
    m = tx_mismatch(chip, t1, e2, ("Z", "Z"), 50, P)
    assert m is None, f"second packet: {m}"


@cocotb.test()
async def test_ser_tx_run_starts_at_first_bit(dut):
    """serial_engine.md Bit stuffing: 'A transmitted packet's run starts
    with its first bit: the idle level before it doesn't count.' NRZ, idle
    0, K = 3, byte 0x00 sent first: its first bit is at the idle level, and
    the stuff bit comes after the 3rd 0 (counting the idle level would put
    it after the 2nd). Expected levels, hand-derived: 000 s1 000 s1 00,
    then 0xFF: 111 s0 111 s0 11."""
    chip = await new_chip(dut)
    cfg = SerCfg(P=6, S=3, K=3)
    data = [0x00, 0xFF]
    bits, _ = ser_tx_bits(cfg, data)
    lv = "".join(str(x) for x, _ in bits)
    assert lv == "000" + "1" + "000" + "1" + "00" + "111" + "0" + "111" + "0" + "11", lv
    a = Asm()
    fw_ser_config(a, cfg)
    a.ldi(0, 0x00); a.stx(0)
    a.ldi(1, 0xFF); a.stx(1)
    fw_spin(a)
    await chip.run(a)
    exp = expected_trace(bits, cfg.P, "Z")
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 60)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 60, cfg.P)
    assert m is None, f"stuffing run at packet start: {m}"


@cocotb.test()
async def test_ser_tx_byte_queued_during_crc_starts_new_packet(dut):
    """serial_engine.md: a packet 'ends when the engine runs out of bytes:
    then, in order, it sends 1. the CRC ...'; 'A byte queued after the
    packet has ended starts a new packet.' NRZ, P = 33, CRC-8 appended.
    Byte 1 is queued; byte 2 is queued about 11 bit times later, while the
    CRC of packet 1 is going out. Expected: packet 1 = byte 1 + its CRC
    (byte 2 is not added to it), then packet 2 = byte 2 + its own CRC, each
    exact. Gap between them: not stated, any number of released cycles
    (including none) is accepted."""
    chip = await new_chip(dut)
    P = 33
    cfg = SerCfg(P=P, S=16, crc_tx=1, width=8, poly=0x07)
    a = Asm()
    fw_ser_config(a, cfg)
    a.ldi(0, 0x3A); a.ldi(1, 0xC5)
    a.stx(0)
    a.delay(11 * P)
    a.stx(1)
    fw_spin(a)
    b1, _ = ser_tx_bits(cfg, [0x3A])
    b2, _ = ser_tx_bits(cfg, [0xC5])
    e1, e2 = expected_trace(b1, P, "Z"), expected_trace(b2, P, "Z")
    await chip.run(a)
    t0 = await tx_capture(chip, ("Z", "Z"), len(e1) + len(e2) + 400)
    n = len(e1) + len(e2) + 400
    got = list(zip(drive_trace(chip, 0, t0, n), drive_trace(chip, 1, t0, n)))
    assert got[:len(e1)] == e1, \
        f"packet 1 (byte 1 + CRC) wrong; first diff at {next(i for i, (g, e) in enumerate(zip(got, e1)) if g != e)}"
    i = len(e1)
    while i < n and got[i] == ("Z", "Z"):
        i += 1
    assert i < 300 + len(e1), "byte queued during the CRC never went out"
    seg = got[i:i + len(e2)]
    assert seg == e2, f"packet 2 (byte 2 + its CRC) wrong, starting {i - len(e1)} cycles after packet 1"
    assert got[i + len(e2)] == ("Z", "Z")


@cocotb.test()
async def test_ser_halt_does_not_stop_engine(dut):
    """serial_engine.md: 'HALT stops the CPU, not the engine: a packet being
    sent or received carries on.' Two bytes queued (one shifting, one
    waiting), then HALT: the whole USB packet (both bytes, CRC16, SE0 SE0
    J) still goes out exactly and the pins are released.
    AMBIGUOUS: isa.md's HALT row still says 'All outputs (including uio_oe)
    hold their last-driven state'; the newer serial_engine.md sentence is
    followed (the engine's pins keep changing after HALT)."""
    chip = await new_chip(dut)
    data = [0x80, 0x4B]
    bits, _ = ser_tx_bits(USB_CFG, data)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.ldi(0, data[0]); a.ldi(1, data[1])
    a.stx(0)
    a.stx(1)
    a.halt()
    await chip.run(a, ext={1: 1})
    exp = expected_trace(bits, 33, "Z")
    t0 = await tx_capture(chip, ("Z", "Z"), len(exp) + 100)
    m = tx_mismatch(chip, t0, exp, ("Z", "Z"), 100, 33)
    assert m is None, f"transmit after HALT: {m}"


@cocotb.test()
async def test_ser_sticky_bits_survive_transmit(dut):
    """serial_engine.md: sticky bits 2-4 are 'cleared by command 15 bit 0 or
    when the next received packet starts (a transmitted packet leaves
    them)'. A received packet that overruns sets bits 2 and 4 (0x14 after
    draining); a transmitted packet follows; afterwards status is still
    0x14 (bit 5 busy back to 0)."""
    chip = await new_chip(dut)
    bits_a, _ = ser_tx_bits(USB_CFG, [0x80, 0xC3, 0x11, 0x22])
    wa = bits_to_wave(bits_a, 33, tail=200, idle_pins=J)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 1, PP)
    a.wait(GO7, 1)
    fw_drain(a)
    a.srd(2, 0); a.store(2, 0)
    a.ldi(1, 0x80); a.stx(1)
    a.ldi(1, 0xD2); a.stx(1)
    a.delay(63, 1)                    # 2016 clocks: the packet is over
    a.srd(2, 0); a.store(2, 1)
    fw_report(a, 2)
    a.halt()
    await chip.run(a, data=[0] * 8, ext={1: 1})
    await chip.wait_drive(MK, "1", 3000)
    await chip.clk(30)
    await play_wave(chip, wa)
    chip.set_ext(GO7, 1)
    got = await chip.host_read_n(2)
    assert got == [0x14, 0x14], f"status before / after a transmit {[hex(x) for x in got]}, spec 0x14 0x14"


# ------------------------------------------------------------------ receive
def rx_collect_prog(cfg, nmax=12, extra=None):
    """Configure; MK = 1 (ready); collect bytes until the end; data[0] =
    count, [1] = status, [2]/[3] = CRC bits 7:0 / 15:8 (SRD k = 0/1/2),
    [4..] = bytes; report 4 + nmax bytes."""
    a = Asm()
    fw_ser_config(a, cfg)
    a.set(MK, 1, PP)
    fw_rx_collect(a, nmax, 4, 0, done_hook=extra)
    a.srd(2, 0); a.store(2, 1)
    a.srd(2, 1); a.store(2, 2)
    a.srd(2, 2); a.store(2, 3)
    fw_report(a, 4 + nmax)
    a.halt()
    return a


async def rx_run(chip, prog, wave, idle_ext, n):
    await chip.run(prog, data=[0] * 32, ext={0: idle_ext[0], 1: idle_ext[1]})
    await chip.wait_drive(MK, "1", 3000, "firmware ready marker")
    await chip.clk(30)
    t_play = chip.cycle
    await play_wave(chip, wave)
    return t_play, await chip.host_read_n(n, timeout=30000)


@cocotb.test()
async def test_ser_rx_usb_packet_and_crc_residual(dut):
    """serial_engine.md Receive with the USB settings: a packet starts when
    the receive pin 'leaves the idle level'; samples S after each edge, then
    every P; stuff bits dropped; NRZI-decoded data bits 'shifted in LSB
    first. Every 8 data bits make a byte' (so SYNC and the 2 CRC field
    bytes are delivered too); SE0 ends the packet; the end is signalled once
    the line is idle (J). SRX: byte -> flag 0, end -> flag 1. SRD: status
    after the end = 0x04 ('2 last packet ended by SE0'; nothing waiting, not
    in a packet, line J so bits 6/7 = 0); 'for USB CRC16 that is the
    residual 0x800D when the packet is good' (SRD k = 1 -> 0x0D, k = 2 ->
    0x80). Waveform from the reference encoder (stuff bits included)."""
    chip = await new_chip(dut)
    data = [0x80, 0xC3, 0xFF, 0xFF, 0x00, 0x7F, 0xFE, 0x01]
    bits, info = ser_tx_bits(USB_CFG, data)
    assert len(info["stuff"]) >= 3
    wave = bits_to_wave(bits, 33, lead=0, tail=300, idle_pins=J)
    exp_bytes = usb_packet_bytes(data)
    summ, crcs = rx_wave_robust(USB_CFG, wave)
    assert summ == [("byte", b) for b in exp_bytes] + [("end", "se0")] and crcs == [0x800D]
    _t, got = await rx_run(chip, rx_collect_prog(USB_CFG), wave, J, 16)
    n = len(exp_bytes)
    assert got[0] == n, f"bytes before the end: {got[0]}, spec {n} ({got})"
    assert got[4:4 + n] == exp_bytes, f"bytes {[hex(x) for x in got[4:4 + n]]} vs {[hex(x) for x in exp_bytes]}"
    assert got[1] == 0x04, f"status after a good packet {got[1]:#04x}, spec 0x04"
    assert (got[2], got[3]) == (0x0D, 0x80), f"CRC register {got[3]:02x}{got[2]:02x}, spec residual 800d"


@cocotb.test()
async def test_ser_rx_resyncs_to_other_bit_rates(dut):
    """serial_engine.md: 'Every edge restarts the bit timer, and the line is
    sampled S clocks after the last edge'; USB settings table: 'P 33 ...
    1.5 Mbit/s is 33.3 clocks: 33 is 1.0% fast'. Packets sent at 33.333
    (the real USB rate), 32 and 34 clocks a bit (about 3% either way) are
    received exactly, residual 0x800D. (The expected result is checked in
    the reference model to not depend on a +-2 cycle sample phase or a 1-4
    cycle synchronizer.)"""
    chip = await new_chip(dut)
    data = [0x80, 0x4B, 0x3F, 0xFF, 0xA5]
    bits, _ = ser_tx_bits(USB_CFG, data)
    exp_bytes = usb_packet_bytes(data)
    fails = []
    for per in (33.333, 32.0, 34.0):
        wave = bits_to_wave(bits, per, lead=0, tail=300, idle_pins=J)
        assert rx_wave_robust(USB_CFG, wave)[0][-1] == ("end", "se0")
        _t, got = await rx_run(chip, rx_collect_prog(USB_CFG, nmax=8), wave, J, 12)
        n = len(exp_bytes)
        if got[0] != n or got[4:4 + n] != exp_bytes or got[1] != 0x04 or got[2:4] != [0x0D, 0x80]:
            fails.append((per, got))
    assert not fails, f"(bit period, report [count, status, crc lo, crc hi, bytes...]): {fails}"


@cocotb.test()
async def test_ser_rx_stuff_error_end_waits_for_idle(dut):
    """serial_engine.md: 'On receive, a stuff bit is dropped; if it is not a
    level change, that is a stuff error and the packet ends.' 'after a
    stuff error ... the rest of the packet is still on the line and the
    idle level comes and goes inside it, so: in se0 mode the engine waits
    for the packet's SE0 and then the idle level'. SYNC + PID, then 9 bit
    times at K (seven equal levels, no stuff bit), then the rest of the
    packet (J and K levels, no SE0), then SE0 SE0 J. Expected: the two
    bytes before the error ('bits left over at the end are not delivered');
    no byte from the rest of the packet (no new packet starts on its J->K
    edges); the end (SRX flag 1, marker on pin 3) only after the final J.
    SRD while the rest of the packet is on the line: bit 3 'stuff error'
    set, bit 1 'in a received packet (until its end, before the wait for
    idle)' clear, bit 0 clear. Final status 0x08 (see the ASSUMPTION in
    test_ser_sticky_bits_cleared_when_next_packet_starts on bit 2)."""
    chip = await new_chip(dut)
    wave, t_rest, t_idle = usb_stuff_error_wave(lead=0)
    summ, _ = rx_wave_robust(USB_CFG, wave)
    assert summ == [("byte", 0x80), ("byte", 0xC3), ("end", "stuff")]
    assert t_idle - t_rest > 1200
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 1, PP)
    a.srx(0); a.store(0, 4)
    a.srx(0); a.store(0, 5)
    a.delay(24, 1)                    # 768 clocks: inside the rest of the packet
    a.srd(2, 0); a.store(2, 2)
    a.ldi(1, 2)
    a.srx(0)
    a.set(MK2, 1, PP)                 # end (or a stray byte) arrived
    fw_store_flag(a, 3, 0)
    a.store(0, 1)
    a.srd(2, 0); a.store(2, 3)
    fw_report(a, 6)
    a.halt()
    t_play, got = await rx_run(chip, a, wave, J, 6)
    assert got[4:6] == [0x80, 0xC3], f"bytes before the error {[hex(x) for x in got[4:6]]}"
    assert got[0] == 1 and got[1] == 0xC3, \
        f"third SRX (flag, Rd) = {got[0:2]}: spec end (1, Rd unchanged 0xC3), no byte from the rest"
    assert got[2] & 0x0B == 0x08, \
        f"status during the wait {got[2]:#04x}: spec bit 3 set, bits 0/1 clear"
    assert got[3] == 0x08, f"status after a stuff error {got[3]:#04x}, spec 0x08"
    rise = [c for c, s in chip.pin_edges(MK2) if s == "1"]
    assert rise, "SRX never signalled the end"
    assert rise[0] > t_play + t_idle, \
        (f"end signalled at {rise[0] - t_play}, before the packet's SE0 + J (J at {t_idle}; "
         f"rest of the packet from {t_rest})")
    assert rise[0] < t_play + t_idle + 120, f"end signalled {rise[0] - t_play - t_idle} cycles after idle"


@cocotb.test()
async def test_ser_rx_stuff_error_nrz_waits_k_plus_1_idle_bits(dut):
    """serial_engine.md, after a stuff error outside se0 mode: the engine
    waits 'for K+1 bit times (1 if K = 0) at the idle level without a break,
    longer than any level inside a stuffed packet', then signals the end.
    NRZ, idle 1, K = 3, P = 40: start bit 0, a 1, then four 0s (the fourth
    is the missing stuff bit: error). The rest of the packet has idle-level
    runs of 3 bit times (120 clocks, less than K+1 = 4), which must not end
    it, and 0 runs whose edges must not start a new packet; then the line
    stays idle. The end comes at least 4 bit times after the final idle
    level starts (bound: > 3 bit times, to allow for synchronizer and
    counting phase) and no byte is delivered."""
    chip = await new_chip(dut)
    P = 40
    cfg = SerCfg(P=P, S=20, idle=1, K=3, rx_en=1)
    L_, H_ = (0, 1), (1, 1)
    wave = ([L_] * P + [H_] * P + [L_] * (4 * P)
            + [H_] * (3 * P) + [L_] * (2 * P) + [H_] * (3 * P) + [L_] * P
            + [H_] * (3 * P) + [L_] * (3 * P))
    t_final = len(wave)
    wave += [H_] * (20 * P)
    summ, _ = rx_wave_robust(cfg, wave)
    assert summ == [("end", "stuff")]
    a = Asm()
    fw_ser_config(a, cfg)
    a.set(MK, 1, PP)
    a.ldi(0, 0x5C)
    a.srx(0)
    a.set(MK2, 1, PP)
    fw_store_flag(a, 3, 0)
    a.store(0, 1)
    a.srd(2, 0); a.store(2, 2)
    fw_report(a, 3)
    a.halt()
    t_play, got = await rx_run(chip, a, wave, H_, 3)
    assert got[0:2] == [1, 0x5C], f"SRX (flag, Rd) = {got[0:2]}, spec end (1, unchanged)"
    assert got[2] == 0x88, f"status {got[2]:#04x}, spec 0x88 (stuff error; pin 0 high)"
    rise = [c for c, s in chip.pin_edges(MK2) if s == "1"]
    assert rise, "end never signalled"
    d = rise[0] - (t_play + t_final)
    assert d > 3 * P, f"end signalled {d} clocks into the final idle run; spec after K+1 = 4 bit times"
    assert d < 4 * P + 60, f"end signalled {d} clocks into the final idle run (4 bit times = {4 * P})"


@cocotb.test()
async def test_ser_rx_can_like_on_pin1_crc15_residual(dut):
    """serial_engine.md: 'rx_pin: receive from pin 0 or pin 1'; CAN-style
    stuffing K = 5 (NRZ); 'for CAN CRC-15, 0' residual. Receive on pin 1,
    idle level 0, while pin 0 toggles (it must be ignored: no se0 mode).
    After the CRC field the line returns to 0: five equal levels and then
    no stuff bit is a stuff error, which ends the packet; the line stays
    at the idle level, so after 'K+1 bit times ... at the idle level' the
    end is signalled. Status 0x08. The CRC register holds 'the CRC over
    every data bit of bytes crc_start onward up to the end, the CRC field
    included': the data bits received after the CRC field here are zeros,
    which keep a zero CRC at 0, so it reads 0 (the doc notes a real CAN
    frame's recessive tail would not)."""
    chip = await new_chip(dut)
    cfg = CAN_CFG.but(idle=0, rx_pin=1, rx_en=1)
    data = [0x35, 0x00, 0xFF, 0x80]
    bits, _ = ser_tx_bits(cfg, data)
    lv = [p0 for p0, _ in bits]
    wave = []
    for i, l in enumerate(lv):
        for j in range(cfg.P):
            wave.append((((i * cfg.P + j) // 7) & 1, l))
    wave += [(1, 0)] * 400
    summ, crcs = rx_wave_robust(cfg, wave)
    assert summ[:4] == [("byte", b) for b in data] and summ[-1] == ("end", "stuff") and crcs == [0]
    exp_bytes = [v for k, v in summ if k == "byte"]
    _t, got = await rx_run(chip, rx_collect_prog(cfg, nmax=10), wave, (1, 0), 14)
    n = len(exp_bytes)
    assert got[0] == n and got[4:4 + n] == exp_bytes, \
        f"bytes {got[:4 + n]}, spec count {n} {exp_bytes}"
    assert got[1] == 0x08, f"status {got[1]:#04x}, spec 0x08 (stuff error)"
    assert got[2:4] == [0, 0], f"CRC-15 residual {got[2:4]}, spec 0"


@cocotb.test()
async def test_ser_rx_sample_point_and_edge_resync(dut):
    """serial_engine.md: 'the line is sampled S clocks after the last edge,
    then every P clocks while no edge comes'; 'Every edge restarts the bit
    timer'; S = k3[3:0]:k2, P = k1[3:0]:k0. NRZ, idle 0, no stuffing, P =
    600. The line goes high for 400 clocks, low for 4500, high for 4800,
    then low. With S = 100 the short first level is sampled: bytes 0x01,
    0xFE. With S = 500 (needs k3) the edge at 400 restarts the timer before
    any sample: bytes 0x80, 0x7F. (S = 244, i.e. k3 ignored, would give
    0x01.)"""
    chip = await new_chip(dut)
    I_, H_ = (0, 1), (1, 1)
    wave = [H_] * 400 + [I_] * 4500 + [H_] * 4800 + [I_] * 3000
    fails = []
    for S, exp in ((100, [0x01, 0xFE]), (500, [0x80, 0x7F])):
        cfg = SerCfg(P=600, S=S, rx_en=1)
        summ, _ = rx_wave_robust(cfg, wave, ds=(1, 2, 3, 4, 5), s_adjs=(-3, 0, 3))
        assert summ == [("byte", b) for b in exp]
        a = Asm()
        fw_ser_config(a, cfg)
        a.set(MK, 1, PP)
        a.srx(0); a.store(0, 0)
        a.srx(0); a.store(0, 1)
        fw_report(a, 2)
        a.halt()
        _t, got = await rx_run(chip, a, wave, I_, 2)
        if got != exp:
            fails.append((S, [hex(x) for x in got], [hex(x) for x in exp]))
    assert not fails, f"(S, got, spec): {fails}"


@cocotb.test()
async def test_ser_srx_outcomes_and_flag(dut):
    """serial_engine.md / isa.md SRX row. A handshake packet SYNC, 0xD2:
      * byte waiting: 'Rd = the byte, flag = 0' (flag preset 1 by CMP);
      * SRD status mid-packet: bit 1 'in a received packet' = 1, bit 0 = 0
        (the byte was taken);
      * after the packet, before reading on: bit 0 (PID waiting) + bit 2
        (SE0) = 0x05;
      * 'A byte is reported before an end that came after it': SRX -> PID,
        flag 0;
      * the end: 'Rd unchanged, flag = 1', quickly (well inside its 4000-
        clock timeout);
      * 'the end is consumed: the next SRX waits for a new byte' -> its 992-
        clock timeout expires: Rd unchanged, flag = 1, >= 992 clocks;
      * status afterwards 0x04."""
    chip = await new_chip(dut)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK2, 0, PP)
    a.ldi(0, 0x5C)
    a.set(MK, 1, PP)
    a.cmp(1, 1)
    a.srx(0)
    fw_store_flag(a, 1, 0)
    a.store(0, 1)
    a.srd(2, 0); a.store(2, 2)
    a.delay(94, 1)                    # 3008 clocks: packet and EOP are over
    a.srd(2, 0); a.store(2, 3)
    a.cmp(1, 1)
    a.srx(0)
    fw_store_flag(a, 1, 4)
    a.store(0, 5)
    a.ldi(0, 0x5C)
    a.set(MK2, 1, KEEP)
    a.srx(0, 125, 1)                  # 4000 clocks
    a.set(MK2, 0, KEEP)
    fw_store_flag(a, 1, 6)
    a.store(0, 7)
    a.set(MK2, 1, KEEP)
    a.srx(0, 31, 1)                   # 992 clocks
    a.set(MK2, 0, KEEP)
    fw_store_flag(a, 1, 8)
    a.store(0, 9)
    a.srd(2, 0); a.store(2, 10)
    fw_report(a, 11)
    a.halt()
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xD2])
    wave = bits_to_wave(bits, 33, tail=200, idle_pins=J)
    assert rx_wave_robust(USB_CFG, wave)[0] == [("byte", 0x80), ("byte", 0xD2), ("end", "se0")]
    _t, got = await rx_run(chip, a, wave, J, 11)
    assert got[0:2] == [0, 0x80], f"first SRX (flag, Rd) = {got[0:2]}, spec (0, 0x80)"
    assert got[2] & 0x3F == 0x02, f"status mid-packet {got[2]:#04x}: spec bit 1 set, bit 0 clear"
    assert got[3] == 0x05, f"status with PID waiting after the end {got[3]:#04x}, spec 0x05"
    assert got[4:6] == [0, 0xD2], f"byte before end: (flag, Rd) = {got[4:6]}, spec (0, 0xD2)"
    assert got[6:8] == [1, 0x5C], f"end: (flag, Rd) = {got[6:8]}, spec (1, unchanged 0x5C)"
    assert got[8:10] == [1, 0x5C], f"after consumed end: (flag, Rd) = {got[8:10]}, spec (1, 0x5C)"
    assert got[10] == 0x04, f"final status {got[10]:#04x}, spec 0x04"
    e = chip.pin_edges(MK2)
    rises = [c for c, s in e if s == "1"]
    falls = [c for c, s in e if s == "0" and c > rises[0]]
    g_end, g_to = falls[0] - rises[0], falls[1] - rises[1]
    assert g_end < 100, f"SRX with an end pending took {g_end} cycles (timeout 4000)"
    assert g_to >= 992, f"SRX after the end was consumed returned after {g_to} cycles (< timeout 992)"


@cocotb.test()
async def test_ser_srx_timeout_encoding_exact(dut):
    """serial_engine.md: 'timeout is mantissa << (exponent * 5) clocks,
    mantissa 0-127 and exponent 0-3 (7 and 2 bits of the immediate)'; isa.md
    SRX row: 'Timeout = imm[6:0] << (imm[8:7] * 5) cycles ... same countdown
    counter as DELAY/WAIT'. Nothing arrives (line idle J), so each SRX
    times out: Rd unchanged (0x5C), flag 1.
    ASSUMPTION: like WAIT ('3+N if a timeout is set', architecture.md) an
    SRX that times out occupies exactly 3 + N cycles, so the marker gap is
    SET (3) + 3 + N."""
    chip = await new_chip(dut)
    cases = [(1, 0), (64, 0), (127, 0), (1, 1), (5, 1), (1, 2), (3, 2), (1, 3)]
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 0, PP)
    a.delay(10)
    a.ldi(0, 0x5C)
    for m, e in cases:
        a.set(MK, 1, KEEP)
        a.srx(0, m, e)
        a.set(MK, 0, KEEP)
        a.delay(10)
    fw_store_flag(a, 3, 0)
    a.store(0, 1)
    fw_report(a, 2)
    a.halt()
    await chip.run(a, data=[0] * 8, ext={1: 1})
    got = await chip.host_read_n(2, timeout=60000)
    assert got == [1, 0x5C], f"(flag, Rd) after timeouts = {got}, spec (1, 0x5C)"
    e = chip.pin_edges(MK)
    rises = [c for c, s in e if s == "1"]
    falls = [c for c, s in e if s == "0" and c > rises[0]]
    gaps = [f - r for r, f in zip(rises, falls)]
    exp = [6 + delay_cycles(m, ex) for m, ex in cases]
    assert gaps == exp, f"SRX timeout gaps {gaps}, spec {exp} for (mant, exp) {cases}"


@cocotb.test()
async def test_ser_srx_zero_mantissa_waits_forever(dut):
    """serial_engine.md: '0 waits forever, like WAIT'; isa.md SRX row:
    'mantissa 0 = unbounded (WAIT's rule)'. For each exponent 0-3 with
    mantissa 0, SRX stays blocked well past any timeout it could be
    mistaken for, then returns the first byte of a packet (0x80, flag 0)."""
    chip = await new_chip(dut)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 0, PP)
    a.set(MK2, 0, PP)
    for e in range(4):
        a.set(MK, 1, KEEP)            # round e: waiting
        a.ldi(0, 0x5C)
        a.cmp(0, 0)
        a.srx(0, 0, e)
        a.set(MK2, 1, KEEP)           # SRX returned
        fw_store_flag(a, 3, 2 * e)
        a.store(0, 2 * e + 1)
        fw_drain(a)
        a.set(MK2, 0, KEEP)
        a.set(MK, 0, KEEP)            # round e done
    fw_report(a, 8)
    a.halt()
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xD2])
    wave = bits_to_wave(bits, 33, tail=100, idle_pins=J)
    await chip.run(a, data=[0] * 16, ext={1: 1})
    rises = lambda: sum(1 for _c, st in chip.pin_edges(MK) if st == "1")  # noqa: E731
    for e, hold in ((0, 2000), (1, 2000), (2, 5000), (3, 40000)):
        await chip.wait_until(lambda: rises() >= e + 1, 4000, f"round {e} ready")
        await chip.clk(20)
        for _ in range(hold):
            await chip.clk()
            assert chip.drive(MK2) == "0", f"SRX mant=0 exp={e} returned with no packet"
        await play_wave(chip, wave)
    got = await chip.host_read_n(8)
    assert got == [0, 0x80] * 4, f"(flag, Rd) per exponent: {got}, spec (0, 0x80) each"


@cocotb.test()
async def test_ser_rx_overrun_and_clear_command(dut):
    """serial_engine.md: 'If a byte completes while the previous one is
    still waiting, the new one replaces it and the sticky overrun bit is
    set.' Firmware reads nothing until a 6-byte packet is over: status =
    0x15 (bit 0 waiting, 2 SE0, 4 overrun). SCFG 15 bit 0: 'clear the
    sticky status bits and a pending end of packet' -> status 0x01 (the
    byte still waits: the command does not name it). SRX then returns the
    *last* byte (the CRC high byte), flag 0; the next SRX gets no end (it
    was cleared) and runs to its 992-clock timeout: flag 1, Rd unchanged.
    Final status 0x00."""
    chip = await new_chip(dut)
    data = [0x80, 0xC3, 0x11, 0x22]
    exp_bytes = usb_packet_bytes(data)
    bits, _ = ser_tx_bits(USB_CFG, data)
    wave = bits_to_wave(bits, 33, tail=200, idle_pins=J)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK2, 0, PP)
    a.set(MK, 1, PP)
    a.wait(GO7, 1)
    a.srd(2, 0); a.store(2, 0)
    a.ldi(3, 1); a.scfg(3, 15)
    a.srd(2, 0); a.store(2, 1)
    a.cmp(0, 0)
    a.srx(0)
    fw_store_flag(a, 3, 2)
    a.store(0, 3)
    a.set(MK2, 1, KEEP)
    a.srx(0, 31, 1)
    a.set(MK2, 0, KEEP)
    fw_store_flag(a, 3, 4)
    a.store(0, 5)
    a.srd(2, 0); a.store(2, 6)
    fw_report(a, 7)
    a.halt()
    await chip.run(a, data=[0] * 8, ext={1: 1})
    await chip.wait_drive(MK, "1", 3000)
    await chip.clk(30)
    await play_wave(chip, wave)
    chip.set_ext(GO7, 1)
    got = await chip.host_read_n(7)
    last = exp_bytes[-1]
    assert got[0] == 0x15, f"status after overrun {got[0]:#04x}, spec 0x15"
    assert got[1] == 0x01, f"status after command 15 bit 0 {got[1]:#04x}, spec 0x01"
    assert got[2:4] == [0, last], f"SRX after overrun (flag, Rd) {got[2:4]}, spec (0, last byte {last:#04x})"
    assert got[4:6] == [1, last], f"SRX after the end was cleared (flag, Rd) {got[4:6]}, spec (1, {last:#04x})"
    assert got[6] == 0x00, f"final status {got[6]:#04x}"
    e = chip.pin_edges(MK2)
    r = [c for c, s in e if s == "1"][0]
    f = [c for c, s in e if s == "0" and c > r][0]
    assert f - r >= 992, f"pending end not cleared by command 15: SRX returned after {f - r} cycles"


@cocotb.test()
async def test_ser_sticky_bits_cleared_when_next_packet_starts(dut):
    """serial_engine.md: 'Bits 2-4 are sticky: set by the event, cleared by
    command 15 bit 0 or when the next packet starts.' Packet A overruns
    (status after draining 0x14); packet B is read in time and ends by SE0
    (0x04: A's overrun gone); packet C ends by a stuff error (0x08: B's SE0
    bit gone; C's own EOP SE0 is only what the engine waits for after the
    error -- 'after a stuff error ... in se0 mode the engine waits for the
    packet's SE0 and then the idle level' -- not the end of the packet, so
    bit 2 stays 0). No clear command is used.
    ASSUMPTION: bit 2 'last packet ended by SE0' is not set by the SE0 seen
    while waiting after a stuff error."""
    chip = await new_chip(dut)
    bits_a, _ = ser_tx_bits(USB_CFG, [0x80, 0xC3, 0x11, 0x22])
    wa = bits_to_wave(bits_a, 33, tail=200, idle_pins=J)
    bits_b, _ = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xD2])
    wb = bits_to_wave(bits_b, 33, tail=200, idle_pins=J)
    wc = usb_stuff_error_wave(lead=0, tail=200)[0]
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 1, PP)
    a.wait(GO7, 1)
    fw_drain(a)
    a.srd(2, 0); a.store(2, 0)
    a.set(MK, 0, KEEP)
    fw_drain(a)
    a.srd(2, 0); a.store(2, 1)
    a.set(MK, 1, KEEP)
    fw_drain(a)
    a.srd(2, 0); a.store(2, 2)
    fw_report(a, 3)
    a.halt()
    await chip.run(a, data=[0] * 8, ext={1: 1})
    await chip.wait_drive(MK, "1", 3000)
    await chip.clk(30)
    await play_wave(chip, wa)
    chip.set_ext(GO7, 1)
    await chip.wait_drive(MK, "0", 3000, "packet A drained")
    await chip.clk(30)
    await play_wave(chip, wb)
    await chip.wait_drive(MK, "1", 3000, "packet B drained")
    await chip.clk(30)
    await play_wave(chip, wc)
    got = await chip.host_read_n(3)
    assert got == [0x14, 0x04, 0x08], f"status after A, B, C = {[hex(x) for x in got]}, spec 0x14 0x04 0x08"


@cocotb.test()
async def test_ser_rx_abandon_command(dut):
    """serial_engine.md k = 15 bit 1: 'abandon the packet being received:
    drop a waiting byte, skip the rest of the packet (see Receive), signal
    no end'; Receive: after an abandon, outside se0 mode, the engine waits
    'for K+1 bit times (1 if K = 0) at the idle level without a break'.
    NRZ, idle 0, P = 40, K = 0. Byte 0xF5 arrives and is left waiting; the
    line stays high for 40 bit times (it would make five 0xFF bytes), then
    returns to idle. Mid-way the firmware reads status (bit 0 waiting, bit
    1 in a packet), abandons, and reads status again: bit 0 clear (the
    byte was dropped). After the line is idle: bits 0/1/3/4 clear, and an SRX
    with a 100-clock timeout runs to its timeout (no end is signalled, no
    byte): flag 1, Rd unchanged. A new packet (0x6B, 0x0D) is then received
    normally."""
    chip = await new_chip(dut)
    P = 40
    cfg = SerCfg(P=P, S=20, rx_en=1)
    I_, H_ = (0, 1), (1, 1)
    w1 = bits_to_wave([(b, 1) for b in [(0xF5 >> i) & 1 for i in range(8)]], P)
    w1 += [H_] * (40 * P)
    w1_idle = [I_] * 600
    w2 = bits_to_wave([(b, 1) for b in [(x >> i) & 1 for x in (0x6B, 0x0D) for i in range(8)]], P)
    w2 += [I_] * 400
    assert rx_wave_robust(cfg, [I_] * 40 + w2)[0][:2] == [("byte", 0x6B), ("byte", 0x0D)]
    assert ser_rx_summary(ser_rx_decode(cfg, [I_] * 40 + w1)[0])[:3] == \
        [("byte", 0xF5), ("byte", 0xFF), ("byte", 0xFF)]   # what abandon must stop
    a = Asm()
    fw_ser_config(a, cfg)
    a.set(MK2, 0, PP)
    a.set(MK, 1, PP)
    a.wait(GO7, 1)                    # harness: byte 1 is waiting, line high
    a.srd(2, 0); a.store(2, 0)
    a.ldi(3, 2); a.scfg(3, 15)
    a.srd(2, 0); a.store(2, 1)
    a.wait(GO7, 0)                    # harness: line idle for a while
    a.srd(2, 0); a.store(2, 2)
    a.ldi(0, 0x5C)
    a.set(MK2, 1, KEEP)
    a.srx(0, 100, 0)
    a.set(MK2, 0, KEEP)
    fw_store_flag(a, 3, 3)
    a.store(0, 4)
    a.set(MK, 0, KEEP)
    a.srx(0); a.store(0, 5)
    a.srx(0); a.store(0, 6)
    fw_report(a, 7)
    a.halt()
    await chip.run(a, data=[0] * 8, ext={0: 0, 1: 1})
    await chip.wait_drive(MK, "1", 3000)
    await chip.clk(30)
    await play_wave(chip, w1[:8 * P + 4 * P])
    chip.set_ext(GO7, 1)
    await play_wave(chip, w1[8 * P + 4 * P:])
    await play_wave(chip, w1_idle)
    chip.set_ext(GO7, 0)
    await chip.wait_drive(MK, "0", 3000, "ready for packet 2")
    await chip.clk(30)
    await play_wave(chip, w2)
    got = await chip.host_read_n(7)
    assert got[0] & 0x03 == 0x03, f"status before abandon {got[0]:#04x}: spec byte waiting, in a packet"
    assert got[1] & 0x01 == 0, f"status after abandon {got[1]:#04x}: the waiting byte was not dropped"
    assert got[2] & 0x1B == 0, \
        f"status after the line went idle {got[2]:#04x}: spec bits 0/1/3/4 clear (bytes kept arriving?)"
    assert got[3:5] == [1, 0x5C], f"SRX after abandon (flag, Rd) {got[3:5]}, spec (1, 0x5C)"
    e = chip.pin_edges(MK2)
    r = [c for c, s in e if s == "1"][0]
    f = [c for c, s in e if s == "0" and c > r][0]
    assert f - r >= 100, f"SRX after abandon returned after {f - r} cycles: an end was signalled"
    assert got[5:7] == [0x6B, 0x0D], f"next packet {[hex(x) for x in got[5:7]]}"


@cocotb.test()
async def test_ser_rx_off_while_transmitting(dut):
    """serial_engine.md: 'Receive is off from the first transmitted bit
    until the line is idle again.' USB settings (rx_en on); the pads carry
    the engine's own transmission back to the receiver (architecture.md
    rule (2): uio_in reflects the pad). During the packet SRD bit 5
    'transmit busy' = 1 and bits 0/1 = 0; afterwards status 0x00 and SRX
    with a 992-clock timeout gets nothing (flag 1, Rd unchanged, full
    timeout). Receive works again after: a packet sent by the harness then
    arrives (0x80, 0xD2, end)."""
    chip = await new_chip(dut)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.set(MK, 0, PP)
    a.set(MK2, 0, PP)
    for i, b in enumerate([0x80, 0xC3, 0x01, 0x02]):
        a.ldi(1, b)
        a.stx(1)
    a.srd(2, 0); a.store(2, 0)
    a.delay(94, 1)
    a.srd(2, 0); a.store(2, 1)
    a.ldi(0, 0x5C)
    a.set(MK, 1, KEEP)
    a.srx(0, 31, 1)
    a.set(MK, 0, KEEP)
    fw_store_flag(a, 3, 2)
    a.store(0, 3)
    a.set(MK2, 1, KEEP)
    a.srx(0); a.store(0, 4)
    a.srx(0); a.store(0, 5)
    a.ldi(0, 0x5C)
    a.srx(0)
    fw_store_flag(a, 3, 6)
    fw_report(a, 7)
    a.halt()
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xD2])
    wave = bits_to_wave(bits, 33, tail=200, idle_pins=J)
    await chip.run(a, data=[0] * 8, ext={1: 1})
    await chip.wait_drive(MK2, "1", 20000, "firmware ready to receive")
    await chip.clk(30)
    await play_wave(chip, wave)
    got = await chip.host_read_n(7)
    assert got[0] & 0x23 == 0x20, f"status during transmit {got[0]:#04x}: spec busy (bit 5), not receiving"
    assert got[1] == 0x00, f"status after transmit {got[1]:#04x}, spec 0x00 (own packet not received)"
    assert got[2:4] == [1, 0x5C], f"SRX after own packet (flag, Rd) {got[2:4]}, spec (1, 0x5C)"
    e = chip.pin_edges(MK)
    r = [c for c, s in e if s == "1"][0]
    f = [c for c, s in e if s == "0" and c > r][0]
    assert f - r >= 992, f"SRX after own packet returned after {f - r} cycles: something was received"
    assert got[4:7] == [0x80, 0xD2, 1], f"receive after transmit: {got[4:7]}, spec 0x80 0xD2 end"


@cocotb.test()
async def test_ser_srd_live_pins_and_other_k(dut):
    """serial_engine.md SRD table: status bit 6 'SE0 on the pins now', bit 7
    'the receive pin now'; 'other | 0'. USB settings with rx_en = 0 (no
    packet can start); the host sets (D+, D-) to J, K, SE0 and (1,1) and
    reads status: rx_pin = 0 -> 0x00 0x80 0x40 0x80; after SCFG k = 4 with
    rx_pin = 1 -> 0x80 0x00 0x40 0x80. Bit 6 is 'both pins low now (in any
    mode)': with se0 mode then turned off, (0,0) still reads 0x40 and (1,0)
    0x00 (rx_pin still 1). SRD k = 3, 7, 15 write 0 to a register holding
    0xFF."""
    chip = await new_chip(dut)
    cfg = USB_CFG.but(rx_en=0)

    def srd_send(a):
        a.wait(PIN_GO, 1)
        a.srd(0, 0)
        a.out(0)
        a.set(PIN_STATUS, 1)
        a.wait(PIN_GO, 0)
        a.set(PIN_STATUS, 0)

    a = Asm()
    fw_ser_config(a, cfg)
    for _ in range(4):
        srd_send(a)
    a.ldi(1, cfg.but(rx_pin=1).flags())
    a.scfg(1, 4)
    for _ in range(4):
        srd_send(a)
    a.ldi(1, cfg.but(rx_pin=1, se0=0).flags())
    a.scfg(1, 4)
    for _ in range(2):
        srd_send(a)
    for k in (3, 7, 15):
        a.ldi(1, 0xFF)
        a.srd(1, k)
        fw_send(a, 1)
    a.halt()
    await chip.run(a, ext={1: 1})
    combos = [(0, 1), (1, 0), (0, 0), (1, 1)]
    got = []
    for _rx in (0, 1):
        for p0, p1 in combos:
            chip.set_ext(0, p0)
            chip.set_ext(1, p1)
            await chip.clk(12)
            got.append(await chip.host_read())
    for p0, p1 in ((0, 0), (1, 0)):
        chip.set_ext(0, p0)
        chip.set_ext(1, p1)
        await chip.clk(12)
        got.append(await chip.host_read())
    got += await chip.host_read_n(3)
    exp = [0x00, 0x80, 0x40, 0x80, 0x80, 0x00, 0x40, 0x80, 0x40, 0x00, 0, 0, 0]
    assert got == exp, f"SRD {[hex(x) if x is not None else x for x in got]}, spec {[hex(x) for x in exp]}"


@cocotb.test()
async def test_ser_flag_and_register_effects(dut):
    """isa.md: SRD 'Flag untouched'; SRX is 'A fifth flag-writer' (CALL
    notes list CMP/TEST-bit/WAIT/ADD/SRX as the flag writers, so SCFG and
    STX do not write it); SCFG/STX: 'Rd is the *source*'; SRD writes Rd
    only. With flag 1 and then flag 0, SCFG, SRD and STX run; the flag
    survives; R0/R1 (sources) are unchanged; SRD k = 3 gives 0 and SRD k = 0
    gives the status (pin 0 high: 0x80) in their destination registers."""
    chip = await new_chip(dut)
    cfg = SerCfg(P=10, S=5)
    a = Asm()
    fw_ser_config(a, cfg)
    a.ldi(0, 0x11); a.ldi(1, 0x22); a.ldi(2, 0x33); a.ldi(3, 0x44)
    a.srd(3, 0)
    a.cmp(0, 0)
    a.scfg(1, 6)
    a.srd(2, 3)
    a.stx(0)
    a.store(3, 10)
    fw_store_flag(a, 3, 0)
    a.ldi(3, 0x99)
    a.cmp(0, 1)
    a.scfg(1, 6)
    a.srd(3, 3)
    a.stx(1)
    a.store(3, 11)
    fw_store_flag(a, 3, 1)
    a.store(0, 2); a.store(1, 3); a.store(2, 4)
    a.load(3, 10); a.store(3, 5)
    a.load(3, 11); a.store(3, 6)
    fw_report(a, 7)
    a.halt()
    await chip.run(a, data=[0] * 16, ext={0: 1, 1: 1})
    got = await chip.host_read_n(7)
    assert got == [1, 0, 0x11, 0x22, 0x00, 0x80, 0x00], \
        f"(flag1, flag0, R0, R1, SRD k3, SRD k0, SRD k3) = {[hex(x) for x in got]}"


@cocotb.test()
async def test_ser_reset_mid_packet(dut):
    """serial_engine.md: 'Registers reset to 0 (engine off)'; architecture.md
    reset state: protocol pins input (uio_oe 0x20); 'Reset -> LOAD'. A reset
    in the middle of a USB transmission releases the pins at once, nothing
    resumes after a new boot, and the status reads 0x00 (not busy, no sticky
    bits; line J)."""
    chip = await new_chip(dut)
    a = Asm()
    fw_ser_config(a, USB_CFG)
    for i, b in enumerate([0x80, 0xC3, 0xFF, 0x00, 0x55, 0xAA]):
        a.ldi(i % 4, b)
        a.stx(i % 4)
    fw_spin(a)
    await chip.run(a, ext={1: 1})
    await chip.wait_until(lambda: chip.drive(1) != "Z", 3000, "transmission started")
    await chip.clk(100)
    await chip.reset()
    for _ in range(20):
        assert chip.oe_int() == 0x20, f"uio_oe {chip.s_oe} after reset mid-packet"
        await chip.clk()
    b = Asm()
    b.wait(PIN_GO, 1)
    b.srd(0, 0)
    b.out(0)
    b.set(PIN_STATUS, 1)
    b.wait(PIN_GO, 0)
    b.set(PIN_STATUS, 0)
    b.halt()
    await chip.boot(b.image())
    chip.set_ext(1, 1)
    await chip.clk(3)
    await chip.start()
    for _ in range(1500):
        await chip.clk()
        assert chip.drive(0) == "Z" and chip.drive(1) == "Z", "engine drove pins after reset"
    assert await chip.host_read() == 0x00


# ===========================================================================
# Code in the data region (isa.md Branch format, 2026-11-04 text)
# ===========================================================================
@cocotb.test()
async def test_code_runs_in_data_region(dut):
    """isa.md Branch format: 'A branch, CALL, RET or fall-through past word
    255 lands in words 256-511, fetches the data region (bytes 512-1023) and
    executes it like any other code. Falling through from word 255 goes to
    256, not 0, and a CALL from there returns to the full 9-bit address.'
    'word w is fetched from bytes 2w/2w+1', so LOAD offset 2*(300-256)+1
    reads the high byte of word 300. Also 3 cycles per instruction there
    (architecture.md 'Uniform 3 cycles/instruction'; its Pipeline section
    now also says words 256-511 are the data region and run as code)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 0x21)                 # 0
    a.set(0, 0, PP)                # 1
    a.jmp(255)                     # 2
    a.org(10)
    a.ldi(2, 0x23); a.out(2); a.ret()          # 10-12
    a.org(255)
    a.out(1)                       # 255
    a.ldi(1, 0x22)                 # 256 (fall-through)
    a.out(1)                       # 257
    a.call(10)                     # 258 -> returns to 259
    a.load(3, 2 * (300 - 256) + 1)  # 259: high byte of word 300
    a.out(3)                       # 260
    a.jmp(300)                     # 261
    a.org(300)
    a.ldi(0, 0x24)                 # 300 = 0x2024
    a.out(0)                       # 301
    a.set(0, 1, KEEP)              # 302
    a.nop()                        # 303
    a.set(0, 0, KEEP)              # 304
    a.jmp(509)                     # 305
    a.org(509)
    a.ldi(0, 0x25); a.out(0); a.halt()         # 509-511
    words = a.words()
    assert len(words) == 512 and words[300] == 0x2024
    await chip.run(a)
    hist = await chip.wait_uo(6, timeout=3000)
    assert hist == [0x21, 0x22, 0x23, 0x20, 0x24, 0x25], f"uo history {[hex(x) for x in hist]}"
    e = chip.pin_edges(0)
    r = [c for c, s in e if s == "1"][0]
    f = [c for c, s in e if s == "0" and c > r][0]
    assert f - r == 6, f"SET/NOP/SET in the data region: {f - r} cycles, spec 6"


@cocotb.test()
async def test_code_stored_into_data_region_executes(dut):
    """isa.md: words 256-511 are 'the data region's bytes, and the CPU
    fetches and runs them like any other code'; STORE writes data byte 512 +
    imm. Firmware STOREs LDI R3,0x5A / OUT R3 / HALT over words 400-402
    (preloaded as LDI R3,0xEE / OUT R3 / HALT) and jumps there."""
    chip = await new_chip(dut)
    new = Asm(); new.ldi(3, 0x5A); new.out(3); new.halt()
    old = Asm(); old.ldi(3, 0xEE); old.out(3); old.halt()
    a = Asm()
    for i, byte in enumerate(new.image()):
        a.ldi(0, byte)
        a.store(0, 2 * (400 - 256) + i)
    a.jmp(400)
    a.org(400)
    for w in old.words():
        a.raw(w)
    await chip.run(a)
    assert await chip.wait_uo(1, timeout=2000) == [0x5A]


@cocotb.test()
async def test_pc_wraps_from_511_to_0(dut):
    """isa.md: 'the PC, the return stack entries and next-PC are all 9
    bits'. ASSUMPTION: falling through word 511 therefore wraps to word 0
    (not stated in words). Word 0-7 count passes in R1; word 511 is a NOP."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(2, 1)        # 0
    a.add(1, 2)        # 1
    a.out(1)           # 2
    a.ldi(3, 2)        # 3
    a.cmp(1, 3)        # 4
    a.beq(7)           # 5
    a.jmp(511)         # 6
    a.halt()           # 7
    a.org(511)
    a.nop()
    await chip.run(a)
    assert await chip.wait_uo(2, timeout=2000) == [1, 2]


# ===========================================================================
# ISA v2 (isa.md "ISA v2", rows 25-28, Reg-reg format function field,
# Reg+immediate sel bit, Branch format 4-entry return stack) -- pass 5
# ===========================================================================
# Spec text these tests rely on (isa.md unless noted):
#  * Row 25 RR: 'AND Rd <= Rd & Rs; OR Rd <= Rd | Rs; SUB Rd <= (Rd - Rs)
#    mod 256, flag = borrow (1 iff Rs > Rd, unsigned -- so SUB/BEQ is
#    "branch if less than"); MOV Rd <= Rs; STOREX writes Rd to data memory
#    at 512 + Rs ...; JR jumps to word word[3]*256 + Rs ... Only SUB touches
#    the flag. Functions 6 and 7: NOP + illegal-opcode flag.'
#  * Reg-reg format: 'function field in word[2:0] ... JR also uses word[3]
#    as its page bit. word[6:4], and word[3] for the other functions, are
#    ignored.'
#  * Rows 26-28: ANDI/ORI (flag untouched), XORI (flag untouched)/ADDI
#    (flag = carry out, as ADD), CMPI flag = (Rd == imm8) / CMPLTI flag =
#    (Rd < imm8) unsigned, 'Rd unchanged'.
#  * ISA v2: 'nothing existing changed encoding or meaning, so every v1
#    program runs unchanged -- except one that nested CALLs on purpose'.
#  * architecture.md: 'Uniform 3 cycles/instruction for everything -- ...
#    register ops, all of it'; 'STOREX (ISA v2) is STORE with the address
#    taken from Rs, same single-cycle write'.
# The sticky illegal-opcode and return-stack misuse flags are 'not
# firmware-readable' and not on a pin; they are not tested.

from spec_helpers import (ref_v2, enc_rrf, enc_ri_sel, V2,  # noqa: E402
                          RR_ILLEGAL_FNS, enc_branch, THREAD_OP, TILLEGAL)

V2_EMIT = {
    "and": lambda a, rd, rs, y: a.and_(rd, rs),
    "or": lambda a, rd, rs, y: a.or_(rd, rs),
    "sub": lambda a, rd, rs, y: a.sub(rd, rs),
    "mov": lambda a, rd, rs, y: a.mov(rd, rs),
    "andi": lambda a, rd, rs, y: a.andi(rd, y),
    "ori": lambda a, rd, rs, y: a.ori(rd, y),
    "xori": lambda a, rd, rs, y: a.xori(rd, y),
    "addi": lambda a, rd, rs, y: a.addi(rd, y),
    "cmpi": lambda a, rd, rs, y: a.cmpi(rd, y),
    "cmplti": lambda a, rd, rs, y: a.cmplti(rd, y),
}


def _emit_v2_case(a, i, op, rd, rs, x, y, pre_flag, emit=None):
    """rs is None for the reg+imm ops (y is then imm8). Presets the flag to
    pre_flag (CMP), loads operands with LDI (not a flag writer), runs the op,
    then reports (0x10*(i%16)) | flag, Rd and (if distinct) Rs."""
    used = [rd] if rs is None else [rd, rs]
    s, t = _others(*used)[:2]
    if pre_flag:
        a.cmp(s, s)
    else:
        a.ldi(s, 0); a.ldi(t, 1)
        a.cmp(s, t)
    a.ldi(rd, x)
    if rs is not None and rs != rd:
        a.ldi(rs, y)
    (emit or V2_EMIT[op])(a, rd, rs, y)
    fw_out_flag(a, s, 0x10 * (i % 16))
    fw_ack(a)
    fw_send(a, rd)
    if rs is not None and rs != rd:
        fw_send(a, rs)


def _expect_v2_case(i, op, rd, rs, x, y, pre_flag):
    if rs is not None and rs == rd:
        y = x
    res, f = ref_v2(op, x, y)
    flag = pre_flag if f is None else f
    out = [0x10 * (i % 16) | flag, res]
    if rs is not None and rs != rd:
        out.append(y)                       # Rs is only read
    return out


async def _run_v2_cases(chip, op, cases, chunk=8, emit=None):
    fails = []
    for base in range(0, len(cases), chunk):
        part = cases[base:base + chunk]
        a = Asm()
        exp = []
        for j, c in enumerate(part):
            _emit_v2_case(a, base + j, op, *c, emit=emit)
            exp.append(_expect_v2_case(base + j, op, *c))
        a.halt()
        assert len(a.words()) <= 256, "harness bug: program exceeds program space"
        await chip.run(a)
        for c, e in zip(part, exp):
            got = await chip.host_read_n(len(e))
            if got != e:
                fails.append((op, c, [hex(v) for v in got], [hex(v) for v in e]))
    return fails


def _flag_opposite(op, x, y, rd, rs):
    """Preset the flag to the opposite of the op's result for writers, so the
    op must write it in both directions; alternate for non-writers."""
    if rs is not None and rs == rd:
        y = x
    _r, f = ref_v2(op, x, y)
    return None if f is None else 1 - f


@cocotb.test()
async def test_v2_and_or_values(dut):
    """isa.md row 25: 'AND Rd <= Rd & Rs; OR Rd <= Rd | Rs ... Only SUB
    touches the flag' (also Branch format: 'LOOP/SHIFT/XOR/AND/OR/MOV/ANDI/
    ORI/XORI are locked to not touch the flag'). Pre-flag alternates and must
    survive, including zero results (no zero flag). Edge values 0x00/0xFF,
    complements, single bits, Rd == Rs (identity)."""
    chip = await new_chip(dut)
    vals = [(0, 1, 0x00, 0x00), (0, 1, 0xFF, 0xFF), (2, 3, 0xA5, 0x5A), (3, 2, 0xFF, 0x00),
            (1, 0, 0x80, 0x81), (0, 2, 0x0F, 0x3C), (1, 3, 0x7F, 0x80), (2, 2, 0xC3, None),
            (3, 0, 0x00, 0xFF), (1, 1, 0x00, None)]
    fails = []
    for op in ("and", "or"):
        cases = [(rd, rs, x, y, i & 1) for i, (rd, rs, x, y) in enumerate(vals)]
        fails += await _run_v2_cases(chip, op, cases)
    assert not fails, f"(op, case(rd,rs,x,y,preflag), got[flag,Rd,Rs], expected): {fails}"


@cocotb.test()
async def test_v2_sub_values_and_borrow(dut):
    """isa.md row 25: 'SUB Rd <= (Rd - Rs) mod 256, flag = borrow (1 iff Rs >
    Rd, unsigned -- so SUB/BEQ is "branch if less than")'. Flag preset to
    the opposite of the expected borrow. Edges: equal operands (0, no
    borrow), 0 - 1 (0xFF, borrow), 0 - 0xFF, 0xFF - 0, the signed boundary
    0x7F/0x80 both ways (unsigned: 0x7F - 0x80 borrows), Rd == Rs (0, no
    borrow)."""
    chip = await new_chip(dut)
    vals = [(0, 1, 0x00, 0x00), (0, 1, 0x00, 0x01), (1, 0, 0x01, 0x00), (2, 3, 0x00, 0xFF),
            (3, 2, 0xFF, 0x00), (0, 2, 0xFF, 0xFF), (1, 3, 0x7F, 0x80), (2, 1, 0x80, 0x7F),
            (3, 0, 0x80, 0x80), (0, 3, 0x80, 0x81), (1, 2, 0x5A, 0x5B), (2, 0, 0xA5, 0x5A),
            (3, 3, 0x80, None), (1, 1, 0x00, None), (0, 0, 0xFF, None)]
    cases = [(rd, rs, x, y, _flag_opposite("sub", x, y, rd, rs)) for (rd, rs, x, y) in vals]
    fails = await _run_v2_cases(chip, "sub", cases)
    assert not fails, f"SUB (op, case, got[flag,Rd,Rs], expected): {fails}"


@cocotb.test()
async def test_v2_mov_values(dut):
    """isa.md row 25: 'MOV Rd <= Rs'; flag untouched ('Only SUB touches the
    flag'); Rs only read. MOV Rd,Rd leaves Rd. Values 0x00, 0xFF, 0x80."""
    chip = await new_chip(dut)
    vals = [(0, 1, 0xFF, 0x00), (1, 0, 0x00, 0xFF), (2, 3, 0x11, 0x80), (3, 2, 0x80, 0x7F),
            (0, 3, 0x5A, 0x5A), (3, 3, 0xA5, None), (2, 2, 0x00, None)]
    cases = [(rd, rs, x, y, i & 1) for i, (rd, rs, x, y) in enumerate(vals)]
    fails = await _run_v2_cases(chip, "mov", cases)
    assert not fails, f"MOV (op, case, got, expected): {fails}"


@cocotb.test()
async def test_v2_rr_register_field_matrix(dut):
    """isa.md Reg-reg format 'opcode(5) | Rd(2) | Rs(2) | reserved(7)' with
    RR's function in word[2:0]; AND/OR/SUB/MOV write Rd only. All 16 (Rd,Rs)
    pairs per function with R0..R3 = 0x11/0x22/0x44/0x88, reading all four
    registers back: right register, right value, nothing else changed."""
    chip = await new_chip(dut)
    init = [0x11, 0x22, 0x44, 0x88]
    fails = []
    for op in ("and", "or", "sub", "mov"):
        pairs = [(rd, rs) for rd in range(4) for rs in range(4)]
        for base in (0, 8):
            a = Asm()
            exp = []
            for (rd, rs) in pairs[base:base + 8]:
                for r in range(4):
                    a.ldi(r, init[r])
                V2_EMIT[op](a, rd, rs, None)
                for r in range(4):
                    fw_send(a, r)
                regs = list(init)
                regs[rd] = ref_v2(op, init[rd], init[rs])[0]
                exp.append(((rd, rs), regs))
            a.halt()
            await chip.run(a)
            for (pair, regs) in exp:
                got = await chip.host_read_n(4)
                if got != regs:
                    fails.append((op.upper(), pair, [hex(v) for v in got], [hex(v) for v in regs]))
    assert not fails, f"(op, (Rd,Rs), R0..R3 got, expected): {fails}"


@cocotb.test()
async def test_v2_andi_ori_values(dut):
    """isa.md row 26 ALUI: 'imm[8] = 0: ANDI Rd <= Rd & imm8; 1: ORI Rd <= Rd
    | imm8. imm8 = imm[7:0]. Flag untouched.' Reg+immediate format: 'imm[8]
    picks one of the opcode's two operations and imm[7:0] is the constant'.
    Constants 0x00, 0xFF, 0x80, 0x01 and values chosen so AND != OR (a swapped
    sel bit is visible). All four Rd."""
    chip = await new_chip(dut)
    vals = [(0, 0xA5, 0x0F), (1, 0xA5, 0xF0), (2, 0xFF, 0x00), (3, 0x00, 0xFF),
            (0, 0x7F, 0x80), (1, 0x80, 0x80), (2, 0x3C, 0x01), (3, 0xFF, 0xFF)]
    fails = []
    for op in ("andi", "ori"):
        cases = [(rd, None, x, k, i & 1) for i, (rd, x, k) in enumerate(vals)]
        fails += await _run_v2_cases(chip, op, cases)
    assert not fails, f"(op, case(rd,-,x,imm8,preflag), got[flag,Rd], expected): {fails}"


@cocotb.test()
async def test_v2_xori_addi_values_and_carry(dut):
    """isa.md row 27 ALUI2: 'imm[8] = 0: XORI Rd <= Rd ^ imm8, flag
    untouched; 1: ADDI Rd <= (Rd + imm8) mod 256, flag = carry out (as ADD)'
    (ADD row: '1 iff Rd + Rs > 255'). ADDI's flag preset to the opposite of
    the carry. Edges: sum 255 (no carry), 256 (0, carry), 0+0, 0xFF+0xFF,
    the 0x7F/0x80 boundary, increment 0xFF+1."""
    chip = await new_chip(dut)
    xv = [(0, 0xA5, 0x5A), (1, 0xFF, 0xFF), (2, 0x00, 0x00), (3, 0x80, 0x01),
          (0, 0x3C, 0xFF), (1, 0x00, 0x80)]
    av = [(0, 0x00, 0x00), (1, 0xFF, 0x01), (2, 0x01, 0xFF), (3, 0xFF, 0xFF),
          (0, 0x80, 0x80), (1, 0x7F, 0x80), (2, 0x7F, 0x01), (3, 0x01, 0xFE),
          (0, 0xFE, 0x01), (1, 0x80, 0x7F), (2, 0x00, 0xFF), (3, 0xF0, 0x10)]
    fails = await _run_v2_cases(chip, "xori", [(rd, None, x, k, i & 1) for i, (rd, x, k) in enumerate(xv)])
    fails += await _run_v2_cases(chip, "addi", [(rd, None, x, k, 1 - ref_v2("addi", x, k)[1])
                                                for (rd, x, k) in av])
    assert not fails, f"(op, case(rd,-,x,imm8,preflag), got[flag,Rd], expected): {fails}"


@cocotb.test()
async def test_v2_cmpi_cmplti_flag(dut):
    """isa.md row 28: 'Rd unchanged. imm[8] = 0: CMPI flag = (Rd == imm8); 1:
    CMPLTI flag = (Rd < imm8), unsigned.' Flag preset to the opposite of the
    expected result. Edges: equal (CMPLTI 0), 0 vs 0, 0 < 1, x < 0 never,
    0xFF vs 0xFF, 0xFE < 0xFF, the unsigned 0x7F/0x80 boundary both ways,
    single-bit differences for CMPI."""
    chip = await new_chip(dut)
    cv = [(0, 0x00, 0x00), (1, 0xFF, 0xFF), (2, 0x80, 0x00), (3, 0x01, 0x00),
          (0, 0x5A, 0x5A), (1, 0x7F, 0xFF), (2, 0xFE, 0xFF), (3, 0x80, 0x80)]
    lv = [(0, 0x00, 0x00), (1, 0x00, 0x01), (2, 0x7F, 0x80), (3, 0x80, 0x7F),
          (0, 0xFF, 0xFF), (1, 0xFE, 0xFF), (2, 0xFF, 0x00), (3, 0x80, 0x80),
          (0, 0x00, 0xFF), (1, 0x7F, 0x7F), (2, 0x01, 0x00), (3, 0x80, 0x81)]
    fails = []
    for op, vals in (("cmpi", cv), ("cmplti", lv)):
        fails += await _run_v2_cases(chip, op, [(rd, None, x, k, 1 - ref_v2(op, x, k)[1])
                                                for (rd, x, k) in vals])
    assert not fails, f"(op, case(rd,-,x,imm8,preflag), got[flag,Rd], expected): {fails}"


@cocotb.test()
async def test_v2_rr_ignored_bits(dut):
    """isa.md Reg-reg format: 'word[6:4], and word[3] for the other functions,
    are ignored' -- AND/OR/SUB/MOV/STOREX with word[3] = 1 and word[6:4] in
    {7, 5, 2} give exactly the word[3:0]-clean result and flag (and STOREX
    does not jump: a JR-like misdecode of word[3] would go to page 1)."""
    chip = await new_chip(dut)
    fails = []
    variants = [(1, 7), (1, 5), (0, 2), (1, 0)]
    for op, x, y in (("and", 0xA5, 0x3C), ("or", 0xA5, 0x3C), ("sub", 0x10, 0x20),
                     ("sub", 0x20, 0x10), ("mov", 0x00, 0xC3)):
        fn = {"and": 0, "or": 1, "sub": 2, "mov": 3}[op]
        cases, emits = [], []
        for i, (page, ign) in enumerate(variants):
            rd, rs = i % 4, (i + 1) % 4
            pre = _flag_opposite(op, x, y, rd, rs)
            cases.append((rd, rs, x, y, (i & 1) if pre is None else pre))
            emits.append(lambda a, rd, rs, _y, p=page, g=ign, f=fn: a.rrf(f, rd, rs, page=p, ign=g))
        for c, e in zip(cases, emits):
            fails += await _run_v2_cases(chip, op, [c], emit=e)
    # STOREX with ignored bits set: writes, does not jump, leaves Rd/Rs/flag
    a = Asm()
    a.ldi(0, 0x6E); a.ldi(1, 0x10); a.ldi(2, 0x00); a.ldi(3, 0x01)
    a.cmp(2, 3)                                   # flag 0
    a.storex(0, 1, page=1, ign=7)                 # mem[0x10] = 0x6E
    fw_out_flag(a, 2, 0x20)                       # 0x20
    a.ldi(0, 0x5D); a.ldi(1, 0x20)
    a.cmp(1, 1)                                   # flag 1
    a.storex(0, 1, page=1, ign=5)                 # mem[0x20] = 0x5D
    fw_out_flag(a, 2, 0x30)                       # 0x31
    a.load(3, 0x10); a.out(3)                     # 0x6E
    a.load(3, 0x20); a.out(3)                     # 0x5D
    a.out(0); a.out(1)                            # 0x5D (dup), 0x20
    a.halt()
    a.org(256 + 0x10)
    a.ldi(0, 0xEE); a.out(0); a.halt()            # trap for a JR misdecode
    a.org(256 + 0x20)
    a.ldi(0, 0xEF); a.out(0); a.halt()
    await chip.run(a)
    hist = await chip.wait_uo(5, timeout=3000)
    assert hist == [0x20, 0x31, 0x6E, 0x5D, 0x20], f"STOREX with ignored bits: {[hex(v) for v in hist]}"
    assert not fails, f"(op, case, got, expected) with word[3]/word[6:4] set: {fails}"


@cocotb.test()
async def test_v2_storex_roundtrip_index_edges(dut):
    """isa.md row 25: 'STOREX writes Rd to data memory at 512 + Rs (the
    indexed counterpart of STORE, reaching the same 256 bytes LOADX reads)';
    LOAD address = 512 + imm; Data memory: STOREX 'writes the same 256
    bytes LOADX reads'. STOREX at indices 0, 1, 0x7F, 0x80, 0xFE, 0xFF (and
    Rd == Rs) read back by LOADX and by LOAD with the same offset; LOAD
    offsets 256 and 511 (fixed-address-only bytes, preset by STORE) are not
    aliased by STOREX index 0 / 0xFF ('Rs is an 8-bit register and can
    address exactly that range'). The very next instruction sees the write
    (architecture.md: STOREX is STORE's 'same single-cycle write'; STORE
    'writes cleanly within its own EXECUTE'). A second STOREX to the same
    index wins. STOREX leaves Rd, Rs and the flag alone."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x5C); a.store(0, 256)
    a.ldi(0, 0x6D); a.store(0, 511)
    a.ldi(0, 0x4B); a.store(0, 0x80 + 256)
    cases = [(0x00, 0xA1, 1, 2), (0x01, 0xB2, 3, 0), (0x7F, 0xC3, 2, 1),
             (0x80, 0xD4, 0, 3), (0xFE, 0xE5, 1, 0), (0xFF, 0xF6, 3, 2)]
    for (idx, v, rd, rs) in cases:
        a.ldi(rd, v); a.ldi(rs, idx)
        a.storex(rd, rs)
    a.ldi(1, 0x42); a.storex(1, 1)                       # Rd == Rs: mem[0x42] = 0x42
    exp = []
    for (idx, v, _rd, _rs) in cases:
        a.ldi(1, idx); a.loadx(2, 1); fw_send(a, 2)
        a.load(3, idx); fw_send(a, 3)
        exp += [v, v]
    a.load(0, 0x42); fw_send(a, 0); exp.append(0x42)
    a.load(0, 256); fw_send(a, 0); exp.append(0x5C)
    a.load(0, 511); fw_send(a, 0); exp.append(0x6D)
    a.load(0, 0x180); fw_send(a, 0); exp.append(0x4B)
    # next-instruction visibility, overwrite, register/flag preservation.
    # (fw_send's WAITs write the flag, so each flag is reported first.)
    a.ldi(0, 0x99); a.ldi(1, 0x30); a.ldi(3, 0x30)
    a.cmp(1, 3)                                          # flag 1
    a.storex(0, 1); a.loadx(2, 1)
    fw_out_flag(a, 3, 0x70); fw_ack(a); exp.append(0x71)  # flag 1 kept
    fw_send(a, 2); exp.append(0x99)
    a.ldi(0, 0x9A); a.storex(0, 1); a.load(2, 0x30)
    fw_send(a, 2); exp.append(0x9A)
    fw_send(a, 0); fw_send(a, 1); exp += [0x9A, 0x30]
    a.ldi(3, 0x31); a.cmp(1, 3)                          # flag 0
    a.storex(1, 3)                                       # mem[0x31] = 0x30
    fw_out_flag(a, 0, 0x80); fw_ack(a); exp.append(0x80)  # flag 0 kept
    a.load(2, 0x31); fw_send(a, 2); exp.append(0x30)
    a.halt()
    assert len(a.words()) <= 256
    await chip.run(a)
    got = await chip.host_read_n(len(exp))
    assert got == exp, f"STOREX/LOADX/LOAD got {[hex(x) for x in got]}, expected {[hex(x) for x in exp]}"


@cocotb.test()
async def test_v2_storex_writes_code_then_jr_runs_it(dut):
    """isa.md: words 256-511 are 'the data region's bytes, and the CPU
    fetches and runs them like any other code'; 'word w is fetched from
    bytes 2w/2w+1'; STOREX writes 512 + Rs; JR 'jumps to word word[3]*256 +
    Rs (... word[3] = 1 reaches words 256-511)'. Firmware STOREXes
    LDI R3,0x5A / OUT R3 / HALT over words 320-322 (data offsets 128-133,
    preloaded as LDI R3,0xEE / OUT R3 / HALT) and JRs to page 1 + 64."""
    chip = await new_chip(dut)
    new = Asm(); new.ldi(3, 0x5A); new.out(3); new.halt()
    old = Asm(); old.ldi(3, 0xEE); old.out(3); old.halt()
    a = Asm()
    for i, byte in enumerate(new.image()):
        a.ldi(0, byte)
        a.ldi(1, 2 * (320 - 256) + i)
        a.storex(0, 1)
    a.ldi(2, 64)
    a.jr(2, page=1)
    a.ldi(0, 0xE0); a.out(0); a.halt()       # fall-through trap
    a.org(64)
    a.ldi(0, 0xE1); a.out(0); a.halt()       # page-0 trap (word[3] ignored)
    a.org(320)
    for w in old.words():
        a.raw(w)
    await chip.run(a)
    assert await chip.wait_uo(1, timeout=2000) == [0x5A]


def _jr_prog(steps, pre_flag, jr_kw=None):
    """JR chain. steps: (target_word, tag). Each step does LDI R1,<low 8
    bits>; JR R1,page; the pad at the target OUTs its tag and jumps to the
    next step. Pads at 255/256/383/384/511 are single JMPs to bodies (no room
    for three words). Word 0 is reached only as the last step: it checks R3
    bit 0 (reset 0, set to 1 just before) to tell a JR from the start.
    One step (to word 200) is executed from page-1 code (word 420), so the
    page comes from word[3], not from the PC. R2 holds 0x6B throughout and
    the flag is preset to pre_flag; both are reported after the chain."""
    jr_kw = jr_kw or (lambda k: {})
    a = Asm()
    a.test(3, 0)                    # 0
    a.beq("at0")                    # 1
    a.jmp("main")                   # 2
    a.label("main")
    a.ldi(2, 0x6B)
    if pre_flag:
        a.cmp(2, 2)
    else:
        a.ldi(0, 0)
        a.cmp(0, 2)
    pads = {}
    for k, (tgt, tag) in enumerate(steps):
        a.label(f"s{k}")
        if tgt == 200:
            a.jmp("hi_step")
            pads["hi"] = k
        else:
            a.ldi(1, tgt & 0xFF)
            a.jr(1, page=tgt >> 8, **jr_kw(k))
            a.ldi(0, 0xE0 + (k & 0xF)); a.out(0); a.halt()   # fall-through trap
        pads[tgt] = (k, tag)
    a.label(f"s{len(steps)}")
    fw_out_flag(a, 0, 0x40)
    a.out(2)
    a.ldi(3, 1)
    a.ldi(1, 0)
    a.jr(1, page=0, **jr_kw(len(steps)))
    a.ldi(0, 0xDF); a.out(0); a.halt()
    a.label("at0")
    a.ldi(0, 0x37); a.out(0); a.halt()
    assert len(a.items) < 128
    for t in (128, 200):         # three-word pads in place
        if t in pads:
            k, tag = pads[t]
            a.org(t)
            a.ldi(0, tag); a.out(0); a.jmp(f"s{k + 1}")
    # bodies for single-word pads, at 220.. (page 0)
    a.org(220)
    single = [t for t in (255, 256, 383, 384, 511) if t in pads]
    for t in single:
        k, tag = pads[t]
        a.label(f"b{t}")
        a.ldi(0, tag); a.out(0); a.jmp(f"s{k + 1}")
    if 255 in pads:
        a.org(255); a.jmp("b255")
    if 256 in pads:
        a.org(256); a.jmp("b256")
    if 383 in pads:
        a.org(383); a.jmp("b383")
    if 384 in pads:
        a.org(384); a.jmp("b384")
    a.org(420)
    a.label("hi_step")
    if "hi" in pads:
        k = pads["hi"]
        a.ldi(1, 200)
        a.jr(1, page=0, **jr_kw(k))
        a.ldi(0, 0xDE); a.out(0); a.halt()
    if 511 in pads:
        a.org(511); a.jmp("b511")
    return a


JR_STEPS = [(128, 0x31), (255, 0x32), (256, 0x33), (383, 0x34), (384, 0x35),
            (511, 0x36), (200, 0x38)]


@cocotb.test()
async def test_v2_jr_both_pages(dut):
    """isa.md row 25: 'JR jumps to word word[3]*256 + Rs (jump tables,
    computed state machines; word[3] = 1 reaches words 256-511)'. Targets
    128, 255 (page 0, Rs = 0xFF), 256 (page 1, Rs = 0), 383/384 (page 1, Rs
    0x7F/0x80), 511 (page 1, Rs = 0xFF), 200 (page 0, JR executed from word
    420 in page 1) and finally word 0 (page 0, Rs = 0). 'Only SUB touches the
    flag': the preset flag (1) survives seven JRs; R2 (never a JR operand)
    keeps 0x6B."""
    chip = await new_chip(dut)
    a = _jr_prog(JR_STEPS, 1)
    await chip.run(a)
    exp = [t for _, t in JR_STEPS] + [0x41, 0x6B, 0x37]
    hist = await chip.wait_uo(len(exp), timeout=6000)
    assert hist == exp, f"JR chain {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_v2_jr_ignored_bits_and_rd_field(dut):
    """isa.md Reg-reg format: for JR 'word[6:4] ... are ignored' (word[3] is
    the page). Same chain as test_v2_jr_both_pages with word[6:4] = 7, 5, 2,
    1, ... and the Rd field varied (including Rd = R2, which must keep 0x6B).
    ASSUMPTION: JR does not write Rd -- row 25 gives JR no register result
    and names Rs as its only operand. Flag preset 0 here (both polarities
    covered between the two tests)."""
    chip = await new_chip(dut)
    a = _jr_prog(JR_STEPS, 0, jr_kw=lambda k: {"rd": (k + 2) % 4, "ign": (7, 5, 2, 1, 3, 6, 4, 7)[k]})
    await chip.run(a)
    exp = [t for _, t in JR_STEPS] + [0x40, 0x6B, 0x37]
    hist = await chip.wait_uo(len(exp), timeout=6000)
    assert hist == exp, f"JR chain {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_v2_jr_timing_both_pages(dut):
    """architecture.md: 'Uniform 3 cycles/instruction for everything'. Marker
    rise (SET, 3) + JR (3) -> marker fall at the JR target: gap 6, for a page
    0 and a page 1 target. A non-taken JR falls into a trap."""
    chip = await new_chip(dut)
    fails = []
    for page, tgt in ((0, 6), (1, 300)):
        a = Asm()
        a.set(0, 0, PP)          # 0
        a.delay(10)              # 1
        a.ldi(1, tgt & 0xFF)     # 2
        a.set(0, 1, KEEP)        # 3
        a.jr(1, page=page)       # 4
        a.nop()                  # 5 (would add 3 if JR fell through)
        if page == 0:
            assert a.here() == 6
        a.set(0, 0, KEEP)        # 6: the target for page 0, too late for page 1
        if page == 0:
            a.halt()
        else:
            a.ldi(0, 0xEE); a.out(0)     # page 1: JR fell through
            a.halt()
            a.org(300)
            a.set(0, 0, KEEP)
            a.halt()
        await chip.run(a)
        await chip.wait_drive(0, "0", 500)
        r = await chip.wait_drive(0, "1", 500)
        f = await chip.wait_drive(0, "0", 500)
        await chip.clk(30)
        if f - r != 6 or chip.uo_hist():
            fails.append((page, tgt, f - r, chip.uo_hist()))
    assert not fails, f"JR (page, target, gap, uo) -- spec gap 6, no trap: {fails}"


@cocotb.test()
async def test_v2_uniform_three_cycles(dut):
    """architecture.md: 'Uniform 3 cycles/instruction for everything -- NOP,
    BRANCH, LOOP, CMP, SET, register ops, all of it' (the only exceptions it
    lists are DELAY, WAIT, STX, SRX); 'STOREX (ISA v2) is STORE with the
    address taken from Rs, same single-cycle write'. Illegal RR functions
    and reserved opcodes 'execute as NOP' (3 cycles). Gap between the two
    marker SETs around one instruction = 3 + 3."""
    chip = await new_chip(dut)
    cases = [
        ("AND", None, lambda a: a.and_(1, 2)),
        ("OR", None, lambda a: a.or_(1, 2)),
        ("SUB no borrow", None, lambda a: a.sub(1, 2)),
        ("SUB borrow", lambda a: a.ldi(2, 1), lambda a: a.sub(1, 2)),
        ("MOV", None, lambda a: a.mov(1, 2)),
        ("STOREX", lambda a: a.ldi(2, 0x40), lambda a: a.storex(1, 2)),
        ("ANDI", None, lambda a: a.andi(1, 0x0F)),
        ("ORI", None, lambda a: a.ori(1, 0xF0)),
        ("XORI", None, lambda a: a.xori(1, 0xFF)),
        ("ADDI no carry", None, lambda a: a.addi(1, 0x01)),
        ("ADDI carry", lambda a: a.ldi(1, 0xFF), lambda a: a.addi(1, 0x01)),
        ("CMPI", None, lambda a: a.cmpi(1, 0x00)),
        ("CMPLTI", None, lambda a: a.cmplti(1, 0x80)),
        ("RR fn 6", None, lambda a: a.rrf(6, 1, 2)),
        ("RR fn 7 all bits", None, lambda a: a.rrf(7, 3, 3, page=1, ign=7)),
        # pass 6: was enc_0op(29, 0x000), which threads.md now makes
        # 'TSTART 0' (starts thread 1 at word 0). cond 11 is the illegal NOP.
        ("THREAD cond 11 addr 0", None, lambda a: a.raw(enc_0op(29, 0x003))),
        ("reserved 30", None, lambda a: a.raw(enc_0op(30, 0x7FF))),
        ("reserved 31", None, lambda a: a.raw(enc_0op(31, 0x555))),
    ]
    fails = []
    for (name, pre, mid) in cases:
        prog = gap_prog(mid, pre=pre)
        try:
            g = await measure_gap(chip, prog, timeout=300)
        except AssertionError as e:
            fails.append((name, str(e)))
            continue
        if g != 6:
            fails.append((name, g))
    assert not fails, f"ISA v2 instructions not 3 cycles (name, gap): {fails}"


# ---------------------------------------------------------------------------
# 4-entry return stack (isa.md Branch format, ISA v2)
# ---------------------------------------------------------------------------
def _call_chain(a, depth_tags, cont_tags, inner_halt=False, page1_from=3):
    """f1..fN: fK OUTs depth_tags[K-1] via R0, CALLs f(K+1) (except the
    last), then OUTs cont_tags[K-1] and RETs. Subroutines from index
    page1_from on live in the data region (words 300+), so return addresses
    and targets are 9-bit."""
    n = len(depth_tags)
    for k in range(n):
        if k == page1_from:
            a.org(300)
        a.label(f"f{k + 1}")
        a.ldi(0, depth_tags[k]); a.out(0)
        if k + 1 < n:
            a.call(f"f{k + 2}")
            a.ldi(0, cont_tags[k]); a.out(0)
        a.ret()


@cocotb.test()
async def test_call_stack_four_deep_returns_in_order(dut):
    """isa.md Branch format: 'CALL/RET: a 4-entry return stack ... CALL
    pushes its own address + 1 and jumps; RET pops the top entry and jumps
    to it. Subroutines may therefore nest four deep'; entries are 9 bits
    ('the PC, the return stack entries and next-PC are all 9 bits'). main ->
    f1 -> f2 -> f3 -> f4 (f3/f4 and their call sites in words 300+), four
    pending, unwinding in order back to main; then the whole chain runs a
    second time (the stack is usable again after draining)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 0x10)
    a.call("f1")
    a.out(1)
    a.ldi(1, 0x20)
    a.call("f1")
    a.out(1)
    a.halt()
    _call_chain(a, [0x01, 0x02, 0x03, 0x04], [0x41, 0x42, 0x43])
    await chip.run(a)
    one = [0x01, 0x02, 0x03, 0x04, 0x43, 0x42, 0x41]
    exp = one + [0x10] + one + [0x20]
    hist = await chip.wait_uo(len(exp), timeout=6000)
    assert hist == exp, f"nested CALL/RET order {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_call_fifth_pending_drops_oldest(dut):
    """isa.md Branch format: 'Push shifts every entry down one place. A fifth
    pending CALL drops the oldest return address (the bottom entry)'; 'CALL
    executes with four return addresses already pending -- the oldest is
    dropped (the count stays 4)'; 'Pop shifts every entry up one place; the
    bottom entry keeps its value'; an orphan RET 'still jumps to the top
    entry's stale value ... and leaves the count at 0'.
    main -> f1 -> f2 -> f3 -> f4 -> f5: main's return address is dropped.
    f5..f2 return in order (0x54, 0x53, 0x52, then f1's continuation). After
    four pops every entry holds f1's continuation address a1, so f1's own RET
    (an orphan) goes back to a1, not to main: f1's continuation counts R1
    0x41, 0x42, 0x43 and halts at 0x44 -- main's 0x10 must never appear.
    (Under either reading of whether an orphan RET also shifts, the target
    is a1: all entries are equal.)"""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 0x41)
    a.ldi(2, 0x01)
    a.ldi(3, 0x44)
    a.call("f1")
    a.ldi(0, 0x10); a.out(0); a.halt()       # main's return: must not run
    a.label("f1")
    a.ldi(0, 0x01); a.out(0)
    a.call("f2")
    a.label("a1")
    a.out(1)
    a.add(1, 2)
    a.cmp(1, 3)
    a.beq("stop")
    a.ret()
    a.label("stop")
    a.halt()
    for k, (tag, cont) in enumerate([(0x02, 0x52), (0x03, 0x53), (0x04, 0x54)]):
        if k == 1:
            a.org(300)
        a.label(f"f{k + 2}")
        a.ldi(0, tag); a.out(0)
        a.call(f"f{k + 3}")
        a.ldi(0, cont); a.out(0)
        a.ret()
    a.label("f5")
    a.ldi(0, 0x05); a.out(0)
    a.ret()
    await chip.run(a)
    exp = [0x01, 0x02, 0x03, 0x04, 0x05, 0x54, 0x53, 0x52, 0x41, 0x42, 0x43]
    hist = await chip.wait_uo(len(exp), timeout=6000)
    await chip.clk(300)
    hist = chip.uo_hist()
    assert hist == exp, f"fifth CALL {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_orphan_ret_after_full_stack_reuses_bottom_entry(dut):
    """isa.md Branch format: 'Pop shifts every entry up one place; the bottom
    entry keeps its value'; orphan RET 'still jumps to the top entry's stale
    value ... and leaves the count at 0'. main (return address m = word 3)
    -> f1 -> f2 -> f3 -> f4 fills all four entries; four RETs drain them and
    leave every entry = m. main then executes RETs with nothing pending:
    each returns to m again. main counts R1 0x10, 0x11, 0x12 and halts."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 0x10)        # 0
    a.ldi(2, 0x01)        # 1
    a.call("f1")          # 2 -> pushes 3
    assert a.here() == 3
    a.out(1)              # 3 = m
    a.add(1, 2)
    a.ldi(3, 0x13)
    a.cmp(1, 3)
    a.beq("done")
    a.ret()               # orphan
    a.ldi(0, 0xEE); a.out(0); a.halt()
    a.label("done")
    a.halt()
    _call_chain(a, [0x01, 0x02, 0x03, 0x04], [0x41, 0x42, 0x43])
    await chip.run(a)
    exp = [0x01, 0x02, 0x03, 0x04, 0x43, 0x42, 0x41, 0x10, 0x11, 0x12]
    await chip.wait_uo(len(exp), timeout=6000)
    await chip.clk(300)
    hist = chip.uo_hist()
    assert hist == exp, f"orphan RET after drain {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_orphan_ret_after_call_ret_pair_goes_to_zero(dut):
    """isa.md Branch format: 'Pop shifts every entry up one place; the bottom
    entry keeps its value'; 'Reset: all four entries 0'; orphan RET 'still
    jumps to the top entry's stale value (0 if nothing was ever called)'.
    One CALL (push 4: [4,0,0,0]) and its RET (pop: [0,0,0,0]) leave the top
    entry 0, so a following orphan RET jumps to word 0. Word 0 sees R3 bit 0
    set and outputs 0x22.
    AMBIGUOUS: 'stale value (0 if nothing was ever called)' can be read as
    'the last address popped' (here 4, which would repeat 0x11 forever); the
    push/pop shift rules give 0, which this test encodes."""
    chip = await new_chip(dut)
    a = Asm()
    a.test(3, 0)          # 0
    a.beq("again")        # 1
    a.ldi(3, 1)           # 2
    a.call("sub")         # 3 -> pushes 4
    a.ldi(0, 0x11)        # 4
    a.out(0)              # 5
    a.ret()               # 6: orphan
    a.ldi(0, 0xEE); a.out(0); a.halt()
    a.label("again")
    a.ldi(0, 0x22); a.out(0); a.halt()
    a.label("sub")
    a.ldi(0, 0x01); a.out(0); a.ret()
    await chip.run(a)
    await chip.clk(400)
    hist = chip.uo_hist()
    assert hist == [0x01, 0x11, 0x22], f"orphan RET after one CALL/RET: {[hex(v) for v in hist]}"


@cocotb.test()
async def test_reset_clears_return_stack(dut):
    """isa.md Branch format: 'Reset: all four entries 0, nothing pending';
    architecture.md Reset values: 'return stack entries=0 and none pending'.
    A first program nests four CALLs (return addresses 21, 41, 61, 81) and
    spins in the innermost; reset; a second program whose words 8-127 all
    jump to a 0xEE trap executes an orphan RET at word 3: it must go to word
    0 (R3 bit 0 set -> 0x5A)."""
    chip = await new_chip(dut)
    p = Asm()
    p.jmp(20)
    for k, at in enumerate((20, 40, 60, 80)):
        p.org(at)
        p.call(at + 20 if k < 3 else 100)
    p.org(100)
    p.label("spin")
    p.delay(200)
    p.jmp("spin")
    await chip.run(p)
    await chip.clk(400)
    await chip.reset()
    q = Asm()
    q.test(3, 0)          # 0
    q.beq("ok")           # 1
    q.ldi(3, 1)           # 2
    q.ret()               # 3: orphan
    q.ldi(0, 0xE0); q.out(0); q.halt()      # 4-6
    q.halt()              # 7
    while q.here() < 128:
        q.jmp("bad")
    q.label("bad")
    q.ldi(0, 0xEE); q.out(0); q.halt()
    q.label("ok")
    q.ldi(0, 0x5A); q.out(0); q.halt()
    await chip.boot(q.image())
    await chip.clk(3)
    await chip.start()
    hist = await chip.wait_uo(1, timeout=2000)
    assert hist == [0x5A], f"orphan RET after reset: {[hex(v) for v in hist]} (stack not cleared)"


@cocotb.test()
async def test_v2_jr_inside_subroutine_then_ret(dut):
    """isa.md row 25: JR is a jump 'to word word[3]*256 + Rs' (jump tables);
    Branch format: only CALL pushes and RET pops.
    ASSUMPTION: JR does not touch the return stack (the doc gives it no
    stack effect). main CALLs a dispatcher that JRs through a computed index
    (R1 = table base + R2) into one of four handlers in page 1; each handler
    OUTs its tag and RETs to main."""
    chip = await new_chip(dut)
    a = Asm()
    for sel in (2, 0, 3, 1):
        a.ldi(2, sel)
        a.call("disp")
        a.ldi(0, 0x80 | sel); a.out(0)
    a.halt()
    a.label("disp")
    a.ldi(1, 0x40)        # table at word 256 + 0x40
    a.add(1, 2)
    a.jr(1, page=1)
    a.ldi(0, 0xEE); a.out(0); a.halt()
    a.org(256 + 0x40)
    for sel in range(4):
        a.jmp(f"h{sel}")
    for sel in range(4):
        a.label(f"h{sel}")
        a.ldi(0, 0x30 + sel); a.out(0); a.ret()
    await chip.run(a)
    exp = []
    for sel in (2, 0, 3, 1):
        exp += [0x30 + sel, 0x80 | sel]
    hist = await chip.wait_uo(len(exp), timeout=4000)
    assert hist == exp, f"JR dispatch {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


# ---------------------------------------------------------------------------
# Illegal / reserved encodings, flag-writer set, v1 compatibility
# ---------------------------------------------------------------------------
def _sentinel(o):
    return (0xC5 ^ (o * 3)) & 0xFF


def _nop_group_prog(encs, pre_flag):
    regs = [0x11, 0x22, 0x33, 0x44]
    offs = sorted(set(regs + [w & 0x1FF for w in encs]))
    assert not {_sentinel(o) for o in offs} & set(regs)
    a = Asm()
    a.set(0, 0, PP)
    for o in offs:
        a.ldi(0, _sentinel(o)); a.store(0, o)
    for r, v in enumerate(regs):
        a.ldi(r, v)
    a.cmp(0, 0) if pre_flag else a.cmp(0, 1)
    a.set(0, 1, KEEP)
    for w in encs:
        a.raw(w)
    a.set(0, 0, KEEP)
    for r in range(4):
        a.out(r)
    fw_out_flag(a, 0, 0x50)
    for o in offs:
        a.load(0, o); a.ldi(1, _sentinel(o)); a.cmp(0, 1); a.bne("bad")
    a.ldi(0, 0x5C); a.out(0); a.halt()
    a.label("bad")
    a.ldi(0, 0xEE); a.out(0); a.halt()
    assert len(a.words()) <= 256
    return a


@cocotb.test()
async def test_v2_illegal_rr_and_reserved_opcodes_are_nop(dut):
    """isa.md Reg-reg format: RR functions '6 and 7 are illegal (execute as
    NOP and set the illegal-opcode flag, like an unassigned opcode)'; row
    30-31: 'Executes as NOP'; Undefined opcode behavior: 'execute as NOP'.
    Pass 6: opcode 29 is THREAD (threads.md); its low bits 0x000 / 0x555 /
    0x2AA are TSTART 0 / TSTOP / TID, so only its cond-11 words ('illegal:
    NOP + illegal-opcode flag') stay in the NOP group.
    Each group runs back to back between two marker SETs: no register
    change (R0..R3 = 0x11/0x22/0x33/0x44 read out), flag preserved (both
    polarities), no data-memory write (sentinels at 512 + each register
    value and 512 + each word's low 9 bits re-checked), no jump (fall-through,
    gap = 3 + 3 per word), no OUT and no pin activity on uio[1,2,3,7] or
    HOST_STATUS."""
    chip = await new_chip(dut)
    g1 = [enc_rrf(rd, rs, fn, page, ign) for fn in RR_ILLEGAL_FNS
          for (rd, rs, page, ign) in ((0, 1, 0, 0), (3, 2, 1, 7), (1, 1, 0, 5), (2, 0, 1, 2))]
    g2 = [enc_0op(op, low) for op in RESERVED_OPS for low in (0x7FF, 0x000, 0x555, 0x2AA)]
    g2 += [enc_branch(THREAD_OP, addr, TILLEGAL) for addr in (0x1FF, 0x000, 0x155, 0x0AA)]
    fails = []
    for name, encs in (("RR fn 6/7", g1), ("opcodes 30-31 + THREAD cond 11", g2)):
        for pre in (0, 1):
            await chip.run(_nop_group_prog(encs, pre))
            await chip.wait_drive(0, "0", 2000)
            r = await chip.wait_drive(0, "1", 2000)
            f = await chip.wait_drive(0, "0", 2000)
            hist = await chip.wait_uo(6, timeout=3000, settle=40)
            pins = [p for p in (1, 2, 3, 7) if chip.pin_hist(p, 1) != ["Z"]]
            st = chip.pin_hist(PIN_STATUS, 1)
            exp = [0x11, 0x22, 0x33, 0x44, 0x50 | pre, 0x5C]
            if f - r != 3 + 3 * len(encs) or hist != exp or pins or st != ["0"]:
                fails.append((name, pre, f - r, 3 + 3 * len(encs),
                              [hex(v) if isinstance(v, int) else v for v in hist], pins, st))
    assert not fails, f"(group, preflag, gap, spec gap, uo, pins touched, STATUS): {fails}"


@cocotb.test()
async def test_v2_call_flag_clobber_writers_and_non_writers(dut):
    """isa.md Branch format: 'CALL also silently clobbers the shared flag if
    the subroutine uses a flag-writer internally (CMP/CMPI/TEST-bit/WAIT/
    ADD/ADDI/SUB/SRX ...)'; 'LOOP/SHIFT/XOR/AND/OR/MOV/ANDI/ORI/XORI are
    locked to not touch the flag'; row 25 'Only SUB touches the flag'; row
    28 CMPLTI writes it. A subroutine of non-writers (AND, OR, MOV, ANDI,
    ORI, XORI, STOREX, JR) returns the caller's flag in both polarities;
    subroutines ending in SUB/ADDI/CMPI/CMPLTI return their own result."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x80)
    a.test(0, 7); a.call("quiet"); fw_out_flag(a, 3, 0x10)        # 0x11
    a.test(0, 0); a.call("quiet"); fw_out_flag(a, 3, 0x20)        # 0x20
    a.test(0, 7); a.call("w_sub0"); fw_out_flag(a, 3, 0x30)       # 0x30
    a.test(0, 0); a.call("w_sub1"); fw_out_flag(a, 3, 0x40)       # 0x41
    a.test(0, 7); a.call("w_addi0"); fw_out_flag(a, 3, 0x50)      # 0x50
    a.test(0, 0); a.call("w_addi1"); fw_out_flag(a, 3, 0x60)      # 0x61
    a.test(0, 7); a.call("w_cmpi0"); fw_out_flag(a, 3, 0x70)      # 0x70
    a.test(0, 0); a.call("w_cmplti1"); fw_out_flag(a, 3, 0x80)    # 0x81
    a.halt()
    a.label("quiet")
    a.ldi(1, 0x00); a.ldi(2, 0xFF)
    a.and_(1, 2); a.or_(1, 2); a.mov(2, 1)
    a.andi(1, 0x00); a.ori(1, 0x00); a.xori(1, 0x00)
    a.storex(2, 1)
    a.ldi_addr(1, "quiet_ret")
    a.jr(1, page=0)
    a.halt()
    a.label("quiet_ret")
    a.ret()
    a.label("w_sub0"); a.ldi(1, 5); a.ldi(2, 5); a.sub(1, 2); a.ret()       # borrow 0
    a.label("w_sub1"); a.ldi(1, 4); a.ldi(2, 5); a.sub(1, 2); a.ret()       # borrow 1
    a.label("w_addi0"); a.ldi(1, 0xFE); a.addi(1, 0x01); a.ret()            # carry 0
    a.label("w_addi1"); a.ldi(1, 0xFF); a.addi(1, 0x01); a.ret()            # carry 1
    a.label("w_cmpi0"); a.ldi(1, 0x80); a.cmpi(1, 0x00); a.ret()            # 0
    a.label("w_cmplti1"); a.ldi(1, 0x7F); a.cmplti(1, 0x80); a.ret()        # 1
    assert a.labels["quiet_ret"] < 256
    await chip.run(a)
    exp = [0x11, 0x20, 0x30, 0x41, 0x50, 0x61, 0x70, 0x81]
    hist = await chip.wait_uo(len(exp), timeout=4000)
    assert hist == exp, f"flag after CALL {[hex(v) for v in hist]}, expected {[hex(v) for v in exp]}"


@cocotb.test()
async def test_v2_ops_after_load_writeback(dut):
    """architecture.md: LOAD/LOADX writeback lands at the end of the next
    instruction's FETCH_LO, 'always before that instruction's own EXECUTE
    ... Hazard-free by construction'. v2 ops consume a just-loaded register
    in the very next instruction (ANDI, SUB with flag, CMPI, STOREX as data,
    JR as target); a MOV into the just-loaded register writes later and wins
    (as the existing LDI case)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x5A); a.store(0, 10)
    a.ldi_addr(0, "tgt"); a.store(0, 11)
    a.ldi(3, 0x77)
    a.ldi(1, 0x00); a.load(1, 10); a.andi(1, 0x0F); fw_send(a, 1)     # 0x0A
    a.ldi(2, 0x0F); a.load(2, 10); a.mov(2, 3); fw_send(a, 2)         # 0x77
    a.ldi(0, 0xFF); a.load(0, 10); a.sub(0, 3)                        # 0x5A-0x77
    fw_out_flag(a, 1, 0x20); fw_ack(a)                                # borrow: 0x21
    fw_send(a, 0)                                                     # 0xE3
    a.ldi(1, 10); a.ldi(0, 0); a.loadx(0, 1); a.cmpi(0, 0x5A)
    fw_out_flag(a, 2, 0x30); fw_ack(a)                                # 0x31
    a.ldi(3, 20); a.ldi(1, 0); a.load(1, 10); a.storex(1, 3)
    a.load(2, 20); fw_send(a, 2)                                      # 0x5A
    a.ldi(1, 0); a.load(1, 11); a.jr(1, page=0)
    a.ldi(0, 0xEE); a.out(0); a.halt()
    a.label("tgt")
    a.ldi(0, 0x6C); a.out(0); a.halt()
    assert a.labels["tgt"] < 256
    await chip.run(a)
    got = await chip.host_read_n(6)
    assert got == [0x0A, 0x77, 0x21, 0xE3, 0x31, 0x5A], f"{[hex(x) for x in got]}"
    await chip.clk(100)
    assert chip.uo() == 0x6C, f"JR through a just-loaded register: uo_out {chip.s_uo}"


@cocotb.test()
async def test_v2_ring_buffer_index_wraps(dut):
    """isa.md Data memory: STOREX 'by register index: tables built at run
    time, FIFOs and ring buffers'; ADDI 'mod 256, flag = carry out'. A
    writer index starting at 0xFE advanced by ADDI 1 wraps 0xFF -> 0x00
    with carry exactly there; four STOREXes land at 0xFE, 0xFF, 0x00, 0x01
    and LOADX reads them back with an independently advanced read index."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(1, 0xFE)                     # write index
    exp = []
    for i, v in enumerate((0xA0, 0xA1, 0xA2, 0xA3)):
        a.ldi(0, v)
        a.storex(0, 1)
        a.addi(1, 0x01)
        fw_out_flag(a, 3, 0x10 * (i + 1)); fw_ack(a)
        exp.append(0x10 * (i + 1) | (1 if i == 1 else 0))
    fw_send(a, 1); exp.append(0x02)
    a.ldi(2, 0xFE)                     # read index
    a.ldi(3, 0x04)
    a.label("rd")
    a.loadx(0, 2)
    fw_send(a, 0)
    a.addi(2, 0x01)
    a.loop(3, "rd")
    exp += [0xA0, 0xA1, 0xA2, 0xA3]
    a.halt()
    await chip.run(a)
    got = await chip.host_read_n(len(exp))
    assert got == exp, f"ring buffer {[hex(x) for x in got]}, expected {[hex(x) for x in exp]}"


@cocotb.test()
async def test_v1_reg_reg_ops_ignore_function_bits(dut):
    """isa.md ISA v2: 'nothing existing changed encoding or meaning'; Reg-reg
    format: for CMP/LOADX/XOR/ADD 'The low 7 bits are reserved and ignored on
    decode: any value executes exactly like 0' -- the function field
    word[2:0] and the page bit word[3] belong to RR (25) only. CMP with
    low bits 0x0D (JR-shaped, page 1) compares and does not jump; LOADX with
    0x04 (STOREX-shaped) reads and does not write; XOR with 0x03 (MOV-shaped)
    XORs; ADD with 0x02 (SUB-shaped) adds with carry; LDI with imm[8] = 1
    still loads (not ORI)."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x33); a.store(0, 0x21)               # mem[0x21] = 0x33
    a.ldi(0, 0x21); a.ldi(1, 0x21)
    a.cmp(0, 1, 0x0D)                              # equal -> flag 1, no jump to 256+0x21
    fw_out_flag(a, 2, 0x10); fw_ack(a)             # 0x11
    a.ldi(2, 0x99)
    a.loadx(2, 1, 0x04)                            # R2 = mem[0x21] = 0x33
    fw_send(a, 2)                                  # 0x33
    a.load(3, 0x21); fw_send(a, 3)                 # still 0x33 (0x99 not written)
    a.ldi(0, 0xF0); a.ldi(1, 0x3C)
    a.xor(0, 1, 0x03); fw_send(a, 0)               # 0xCC (MOV would give 0x3C)
    a.ldi(0, 0xF0)
    a.add(0, 1, 0x02)                              # 0x12C -> 0x2C carry (SUB: 0xB4 no borrow)
    fw_out_flag(a, 2, 0x20); fw_ack(a)             # 0x21
    fw_send(a, 0)                                  # 0x2C
    a.ldi(3, 0x05, imm8=1); fw_send(a, 3)          # 0x05
    a.halt()
    a.org(256 + 0x21)
    a.ldi(0, 0xEE); a.out(0); a.halt()
    await chip.run(a)
    got = await chip.host_read_n(7)
    assert got == [0x11, 0x33, 0x33, 0xCC, 0x21, 0x2C, 0x05], f"{[hex(x) for x in got]}"


# ===========================================================================
# Two hardware threads (docs/threads.md; isa.md rows 1 HALT and 29 THREAD)
# -- spec-conformance pass 6
# ===========================================================================
# Spec text these tests rely on (threads.md unless noted):
#  * 'After reset and boot, thread 0 runs from word 0 and thread 1 is
#    stopped.' 'HALT stops the thread that executes it. The other thread, if
#    running, carries on. With both stopped nothing executes any more ... a
#    stopped thread can be restarted only by the other thread's TSTART (or
#    by reset).'
#  * THREAD (29), branch format: cond 00 TSTART addr ('its PC = addr, its
#    return stack emptied (count 0; entries unchanged), any blocking
#    instruction it was parked in abandoned. Its R0-R3, flag and timer keep
#    their values. Works whether it was stopped or running.'); 01 TSTOP
#    ('the other thread stops, abandoning any parked instruction. addr
#    ignored'); 10 TID ('flag = the executing thread's number (0 or 1). addr
#    ignored'); 11 illegal: NOP + illegal-opcode flag.
#  * 'An abandoned instruction has no effect at all: no register, flag, byte
#    taken from the serial engine or byte queued to it.'
#  * Per thread: PC, R0-R3, the flag, the return stack, the countdown timer.
#    Shared: memory, protocol pins and their drive modes, uo_out, the serial
#    engine, HOST_STATUS/HOST_ERROR.
#  * Scheduling rules 1-6 and 'What this means for pin timing'.
#
# Timing convention (as in the rest of this file): cycle c is the clock
# period that ends at the rising edge just before falling edge c; a SET that
# commits in cycle c is first seen at falling edge c (both marker edges have
# the same output latency, so distances between them are exact). An input
# changed just after falling edge t is first visible to a WAIT in cycle t+3
# (architecture.md: 'Edges 1 and 2 load the two synchronizer flops, and WAIT
# leaves EXECUTE at edge 3'; threads.md rule 4: a parked WAIT reads 'the same
# synchronized level a running WAIT reads').
#
# 'Busy' other thread = an endless NOP/JMP loop: always ready, every
# instruction 3 cycles. With it, rules 2/3/5/6 fix every cycle except one
# (AMBIGUOUS, see spec_helpers.busy_finish): whether a condition latched in
# cycle X is visible at an instruction boundary in that same cycle X. Where
# that matters the test accepts both values; everywhere else it is exact.

from spec_helpers import TSTART, TSTOP, TID, busy_finish  # noqa: E402,F401


def spin_nops(a, lbl):
    """Busy thread body: always ready, 3-cycle instructions only."""
    a.label(lbl)
    a.nop()
    a.jmp(lbl)


def poll_mem_nonzero(a, reg, off):
    """Loop until data[off] != 0 (CMPI flag = equal; BEQ = flag set)."""
    lbl = a.fresh()
    a.label(lbl)
    a.load(reg, off)
    a.cmpi(reg, 0)
    a.beq(lbl)


def pulses(chip, b):
    """(rise cycle, width) of every high pulse of uio[b] since mark()."""
    out, r = [], None
    for c, st in chip.pin_edges(b):
        if st == "1":
            r = c
        elif r is not None:
            out.append((r, c - r))
            r = None
    return out


async def assert_frozen(chip, cycles_each=100, what="both threads stopped"):
    """isa.md HALT: 'freezes the FSM -- stops fetching, no further state
    changes ... HOST_GO does not resume from HALT'."""
    snap = (chip.s_uo, chip.s_oe, chip.s_out)
    for i in range(6):
        chip.set_ext(PIN_GO, i & 1)
        chip.set_ui(0x5A ^ i)
        chip.set_ext(7, i & 1)
        for _ in range(cycles_each):
            await chip.clk()
            assert (chip.s_uo, chip.s_oe, chip.s_out) == snap, \
                f"state changed with {what}: {snap} -> {(chip.s_uo, chip.s_oe, chip.s_out)}"
    chip.set_ext(PIN_GO, 0)


def fw_regs_flag_report(a, save):
    """Report R0, R1, R2, R3, flag (5 host reads) without disturbing R0-R3
    (R3 is stashed at data[save]; the flag goes to data[save+1] BEFORE any
    WAIT, since 'Every WAIT writes the shared flag' and fw_send WAITs)."""
    a.store(3, save)
    fw_store_flag(a, 3, save + 1)
    a.load(3, save)
    for r in range(4):
        fw_send(a, r)
    a.load(3, save + 1)
    fw_send(a, 3)
    a.load(3, save)


# ---------------------------------------------------------------- semantics
@cocotb.test()
async def test_thr_tid_and_shared_subroutine(dut):
    """threads.md TID: 'flag = the executing thread's number (0 or 1). addr
    ignored. Lets one subroutine serve both threads.' Thread 0: flag preset
    1, TID (addr 0x1FF) -> 0. Thread 1: flag preset 0, TID (addr 0x0AA) ->
    1. Both CALL one subroutine that picks 0x40 + TID. Report: [T0 TID flag,
    T1 TID flag, T0 result, T1 result] = [0, 1, 0x40, 0x41]. Data memory is
    shared ('Threads talk through data memory')."""
    chip = await new_chip(dut)
    a = Asm()
    a.cmp(0, 0)                    # flag 1
    a.tid(0x1FF)                   # flag 0, no jump
    fw_store_flag(a, 1, 0x50)
    a.tstart("t1")
    a.cmp(0, 0)                    # flag 1 again: 'who' must overwrite it
    a.call("who")
    a.store(0, 0x52)
    poll_mem_nonzero(a, 1, 0x53)
    fw_report(a, 4, base=0x50)
    a.halt()
    a.label("who")
    a.ldi(0, 0x40)
    a.tid()
    a.beq("who1")
    a.ret()
    a.label("who1")
    a.ldi(0, 0x41)
    a.ret()
    a.label("t1")
    a.ldi(0, 1)
    a.cmp(0, 1)                    # thread 1's R1 = 0 -> flag 0
    a.tid(0x0AA)                   # flag 1, no jump
    fw_store_flag(a, 1, 0x51)
    a.ldi(0, 1)
    a.cmp(0, 2)                    # flag 0 before the CALL
    a.call("who")
    a.store(0, 0x53)
    a.halt()
    await chip.run(a, data=[0] * 256)
    got = await chip.host_read_n(4)
    assert got == [0, 1, 0x40, 0x41], \
        f"[T0 TID flag, T1 TID flag, T0 who, T1 who] = {[hex(x) for x in got]}, spec [0, 1, 0x40, 0x41]"


@cocotb.test()
async def test_thr_registers_and_flag_private_kept_across_restart(dut):
    """threads.md: 'Registers are not shared: thread 1's R0 is a different
    register from thread 0's R0'; the flag is per thread; TSTART: 'Its
    R0-R3, flag and timer keep their values. Works whether it was stopped
    or running'; HALT stops only the executing thread, which 'can be
    restarted only by the other thread's TSTART'.
    Phase 1 (T0): R0-R3 = 0x10-0x13, flag 1, TSTART T1, HALT.
    Phase 2 (T1): reports its R0-R3 and flag = 0,0,0,0,0, loads 0xA0-0xA3,
    TSTARTs the HALTed T0 at t0b, HALT.
    Phase 3 (T0): reports 0x10-0x13, flag 1 (kept across HALT+restart, not
    T1's 0), sets flag 1 again, TSTARTs the HALTed T1 at t1b, HALT.
    Phase 4 (T1): reports 0xA0-0xA3 (kept) and flag 0 (its own, not T0's 1).
    ASSUMPTION: thread 1's registers and flag are 0 after reset (isa.md
    'Reset value: all registers 0'; architecture.md 'flag=0'; threads.md
    does not restate it for thread 1)."""
    chip = await new_chip(dut)
    a = Asm()
    for r in range(4):
        a.ldi(r, 0x10 + r)
    a.cmp(0, 0)
    a.tstart("t1")
    a.halt()
    a.label("t0b")
    fw_regs_flag_report(a, 0x60)
    a.cmp(0, 0)                    # T0 flag 1 again (its WAITs cleared it)
    a.tstart("t1b")
    a.halt()
    a.label("t1")
    fw_regs_flag_report(a, 0x62)
    for r in range(4):
        a.ldi(r, 0xA0 + r)
    a.tstart("t0b")
    a.halt()
    a.label("t1b")
    fw_regs_flag_report(a, 0x62)
    a.halt()
    await chip.run(a, data=[0] * 256)
    got = await chip.host_read_n(15)
    exp = [0, 0, 0, 0, 0, 0x10, 0x11, 0x12, 0x13, 1, 0xA0, 0xA1, 0xA2, 0xA3, 0]
    assert got == exp, (f"[T1 R0-R3 flag | T0 R0-R3 flag | T1 R0-R3 flag] = "
                        f"{[hex(x) for x in got]}, spec {[hex(x) for x in exp]}")


@cocotb.test()
async def test_thr_return_stacks_private_tstart_keeps_entries(dut):
    """threads.md: the return stack is per thread; TSTART empties the other
    thread's stack '(count 0; entries unchanged)'. isa.md: an orphan RET
    'jumps to the top entry and shifts the entries up'. T1: CALL s1 -> CALL
    s2 -> HALT (entries A2, A1). T0, itself inside CALL s0, TSTARTs T1 at a
    bare RET: it must go to A2 (writes 0xB2), whose RET goes to A1 (writes
    0xB1). T0's own RET then returns to A0 (writes 0xA0), untouched by T1's
    pushes. The count reset is not pin-visible (only the debug flag reads
    it)."""
    chip = await new_chip(dut)
    a = Asm()
    a.tstart("t1")
    a.call("s0")
    a.ldi(0, 0xA0); a.store(0, 0x70)             # A0
    fw_report(a, 4, base=0x70)
    a.halt()
    a.label("s0")
    poll_mem_nonzero(a, 1, 0x73)                 # T1 halted inside s2
    a.tstart("r1")
    poll_mem_nonzero(a, 1, 0x72)
    a.ret()
    a.label("t1")
    a.call("s1")
    a.ldi(0, 0xB1); a.store(0, 0x72); a.halt()   # A1
    a.label("s1")
    a.call("s2")
    a.ldi(0, 0xB2); a.store(0, 0x71); a.ret()    # A2
    a.label("s2")
    a.ldi(0, 1); a.store(0, 0x73); a.halt()
    a.label("r1")
    a.ret()
    await chip.run(a, data=[0] * 256)
    got = await chip.host_read_n(4)
    assert got == [0xA0, 0xB2, 0xB1, 0x01], \
        f"[T0 RET, T1 RET->A2, A2 RET->A1, sync] = {[hex(x) for x in got]}, spec [a0, b2, b1, 01]"


@cocotb.test()
async def test_thr_tstart_running_thread_into_data_region(dut):
    """threads.md TSTART: 'the other thread runs from word addr: its PC =
    addr ... Works whether it was stopped or running'; registers kept;
    addr(9) reaches words 256-511 (isa.md Branch format). T1 spins toggling
    pin 1 with R1 = 0x5A; T0 TSTARTs it at word 300, where it stores R1 to a
    mailbox and OUTs 0xC3. T0 then OUTs the mailbox: uo = [0xC3, 0x5A]; pin
    1 stops toggling."""
    chip = await new_chip(dut)
    a = Asm()
    a.tstart("t1")
    a.ldi(1, 40)
    a.label("w")
    a.loop(1, "w")
    a.tstart(300)
    poll_mem_nonzero(a, 1, 0x40)
    a.load(2, 0x40)
    a.out(2)
    a.halt()
    a.label("t1")
    a.ldi(1, 0x5A)
    a.set(1, 0, PP)
    a.label("l1")
    a.set(1, 1, KEEP)
    a.set(1, 0, KEEP)
    a.jmp("l1")
    a.org(300)
    a.store(1, 0x40)
    a.ldi(0, 0xC3)
    a.out(0)
    a.halt()
    # mailbox data[0x40] = byte 576 = word 288: inside the zero (NOP) padding
    # before word 300, so it starts at 0.
    await chip.run(a)
    hist = await chip.wait_uo(2, timeout=3000, settle=10)
    assert hist == [0xC3, 0x5A], f"uo {[hex(x) for x in hist]}, spec [c3, 5a]"
    t_c3 = next(c for c, v in chip.uo_edges() if v == 0xC3)
    await chip.clk(400)
    p1 = pulses(chip, 1)
    assert len(p1) >= 4, f"thread 1 never toggled pin 1 before the restart: {p1}"
    late = [c for c, _ in chip.pin_edges(1) if c > t_c3 + 20]
    assert not late, f"pin 1 still toggling after TSTART moved thread 1: edges at {late[:5]}"


@cocotb.test()
async def test_thr_tstart_abandons_parked_wait_and_delay(dut):
    """threads.md TSTART: 'any blocking instruction it was parked in
    abandoned. Its R0-R3, flag and timer keep their values'; 'An abandoned
    instruction has no effect at all: no register, flag ...'; rule 3: a
    blocking instruction 'while the other thread is ready parks'.
    T0: flag 1, WAIT p1,1 (unbounded; parks: T1 is busy counting). T1
    TSTARTs T0 at t0b: T0 reports its flag = 1 (the WAIT, which would have
    written 0, had no effect) -> OUT 0x31. T0 then TSTARTs the HALTed T1 and
    parks in a DELAY of 31<<15 (~1M cycles); T1 TSTARTs T0 at t0c after ~30
    instructions -> 0x42 well before the DELAY could end. Raising pin 1
    afterwards does nothing (the WAIT is gone); pin 7 then releases t0c's
    own WAIT -> 0x43. 0xEE/0xEF would mean an abandoned instruction
    completed."""
    chip = await new_chip(dut)
    a = Asm()
    a.tstart("t1")
    a.cmp(0, 0)
    a.wait(1, 1)
    a.ldi(3, 0xEE); a.out(3); a.halt()
    a.label("t0b")
    fw_out_flag(a, 3, 0x30)
    a.tstart("t1c")
    a.delay(31, 3)
    a.ldi(3, 0xEF); a.out(3); a.halt()
    a.label("t0c")
    a.ldi(3, 0x42); a.out(3)
    a.wait(7, 1)
    a.ldi(3, 0x43); a.out(3); a.halt()
    a.label("t1")
    a.ldi(1, 60)
    a.label("l1")
    a.loop(1, "l1")
    a.tstart("t0b")
    a.halt()
    a.label("t1c")
    a.ldi(1, 30)
    a.label("l2")
    a.loop(1, "l2")
    a.tstart("t0c")
    a.halt()
    await chip.run(a)
    hist = await chip.wait_uo(2, timeout=3000, settle=20)
    assert hist == [0x31, 0x42], (f"uo {[hex(x) for x in hist]}: spec [31 (flag kept, abandoned "
                                  f"WAIT wrote nothing), 42 (parked DELAY abandoned)]")
    chip.set_ext(1, 1)
    await chip.clk(300)
    assert chip.uo_hist() == [0x31, 0x42], f"abandoned WAIT acted on its pin: {chip.uo_hist()}"
    chip.set_ext(7, 1)
    assert await chip.wait_uo(3, timeout=500, settle=20) == [0x31, 0x42, 0x43]


@cocotb.test()
async def test_thr_tstop_running_and_parked(dut):
    """threads.md TSTOP: 'the other thread stops, abandoning any parked
    instruction. addr ignored.' Rule 1: with one thread running, 'Every
    instruction takes 3 cycles'. TSTART after TSTOP restarts it at the new
    addr.
      * T1 toggles pin 1 forever; T0 TSTOPs it (addr 0x1FF): no pin-1 edge
        after T0's next marker, and T0's SET/NOP/SET pulse is 6 cycles.
      * T1 drives pin 2 high and parks in DELAY 300 before driving it low;
        T0 TSTOPs it ~180 cycles in and waits 400: pin 2 never falls.
      * T0 TSTARTs T1 at t1b (drives pin 3 high): it runs from there."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    a.ldi(1, 40)
    a.label("w1")
    a.loop(1, "w1")
    a.tstop(0x1FF)
    a.set(0, 1, KEEP)
    a.nop()
    a.set(0, 0, KEEP)
    a.tstart("t1d")
    a.ldi(1, 30)
    a.label("w2")
    a.loop(1, "w2")
    a.tstop()
    a.delay(400)
    a.tstart("t1b")
    a.delay(50)
    a.ldi(0, 0x77); a.out(0); a.halt()
    a.label("t1")
    a.set(1, 0, PP)
    a.label("l1")
    a.set(1, 1, KEEP)
    a.set(1, 0, KEEP)
    a.jmp("l1")
    a.label("t1d")
    a.set(2, 1, PP)
    a.delay(300)
    a.set(2, 0, KEEP)
    a.halt()
    a.label("t1b")
    a.set(3, 1, PP)
    a.halt()
    await chip.run(a)
    assert await chip.wait_uo(1, timeout=4000, settle=50) == [0x77]
    p0 = pulses(chip, 0)
    assert [w for _, w in p0] == [6], f"T0 marker pulses {p0}: spec one pulse of 6 (single-thread)"
    r0 = p0[0][0]
    e1 = chip.pin_edges(1)
    assert len(e1) >= 6, f"thread 1 did not toggle pin 1 before TSTOP: {e1}"
    assert all(c < r0 for c, _ in e1), f"pin 1 edges after TSTOP: {[c for c, _ in e1 if c >= r0]}"
    assert chip.pin_hist(2, 1) == ["Z", "1"], \
        f"pin 2 {chip.pin_hist(2, 1)}: spec stays 1 (parked DELAY abandoned, SET low never runs)"
    assert chip.pin_hist(3, 1) == ["Z", "1"], f"pin 3 {chip.pin_hist(3, 1)}: TSTART after TSTOP"


@cocotb.test()
async def test_thr_halt_stops_one_thread_chip_freezes_when_both(dut):
    """threads.md: 'HALT stops the thread that executes it. The other
    thread, if running, carries on. With both stopped nothing executes any
    more, exactly as HALT on a single-thread core'. Rules 1/2: T1's pin-1
    pulse (SET 1 / SET 0) is 6 cycles while T0 is busy and 3 once T0 has
    HALTed. When T1 HALTs too, every output holds and HOST_GO, ui_in and
    pin 7 changes do nothing (isa.md HALT)."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    a.ldi(1, 40)
    a.label("w")
    a.loop(1, "w")
    a.set(0, 1, KEEP)
    a.halt()
    a.set(0, 0, KEEP)              # never runs
    a.halt()
    a.label("t1")
    a.set(1, 0, PP)
    a.ldi(1, 150)
    a.label("l1")
    a.set(1, 1, KEEP)
    a.set(1, 0, KEEP)
    a.loop(1, "l1")
    a.ldi(2, 0x5A); a.out(2)
    a.halt()
    a.set(1, 1, KEEP)              # never runs
    await chip.run(a)
    assert await chip.wait_uo(1, timeout=4000, settle=30) == [0x5A]
    h = [c for c, s in chip.pin_edges(0) if s == "1"][0]
    p1 = pulses(chip, 1)
    before = [w for r, w in p1 if r < h - 12]
    after = [w for r, w in p1 if r > h + 12]
    assert len(before) >= 5 and set(before) == {6}, f"T1 pulses while T0 busy: {before}, spec 6"
    assert len(after) >= 100 and set(after) == {3}, \
        f"T1 pulses after T0 HALTed: {sorted(set(after))} (n={len(after)}), spec 3 and T1 carries on"
    assert len(p1) == 150, f"T1 made {len(p1)} pulses, spec 150"
    assert chip.drive(0) == "1", "T0's pin changed after its HALT"
    await assert_frozen(chip)


@cocotb.test()
async def test_thr_cond11_is_nop_with_other_running(dut):
    """threads.md THREAD cond 11: 'illegal: NOP + illegal-opcode flag'.
    With T1 running (toggling pin 1) T0 executes cond-11 words whose addr is
    a trap (SET pin 3 / OUT 0xEE): no jump, the flag is preserved in both
    polarities (0x31, 0x40), T1 is neither stopped nor restarted (pin 1
    keeps toggling after T0 HALTs; pin 3 never driven). Thread 1 is still
    stopped after a cond-11 word executed with it stopped (pin 3 stays Z)."""
    chip = await new_chip(dut)
    a = Asm()
    a.thread(TILLEGAL, "trap")     # thread 1 stopped: must not start it
    a.delay(60)
    a.tstart("t1")
    a.ldi(1, 10)
    a.label("w")
    a.loop(1, "w")
    a.cmp(0, 0)
    a.thread(TILLEGAL, "trap")
    fw_out_flag(a, 2, 0x30)
    a.ldi(0, 1)
    a.cmp(0, 1)
    a.thread(TILLEGAL, "trap")
    a.thread(TILLEGAL, 0)
    fw_out_flag(a, 2, 0x40)
    a.halt()
    a.label("trap")
    a.set(3, 1, PP)
    a.ldi(0, 0xEE); a.out(0)
    a.halt()
    a.label("t1")
    a.set(1, 0, PP)
    a.label("l1")
    a.set(1, 1, KEEP)
    a.set(1, 0, KEEP)
    a.jmp("l1")
    await chip.run(a)
    hist = await chip.wait_uo(2, timeout=2000, settle=10)
    t40 = chip.cycle
    await chip.clk(300)
    assert hist == [0x31, 0x40] and chip.uo_hist() == [0x31, 0x40], \
        f"uo {chip.uo_hist()}: spec [31, 40] (flag preserved, no jump)"
    assert chip.pin_hist(3, 1) == ["Z"], f"pin 3 {chip.pin_hist(3, 1)}: cond 11 jumped or started a thread at the trap"
    late = [c for c, _ in chip.pin_edges(1) if c > t40]
    assert len(late) >= 20, f"thread 1 stopped by cond 11 (pin-1 edges after: {len(late)})"


@cocotb.test()
async def test_thr_shared_memory_pins_modes_uo(dut):
    """threads.md Shared: 'program and data memory', 'protocol pins, their
    sticky drive modes, uo_out'. T0 writes 0x3C to a mailbox; T1 LOADs and
    OUTs it (uo 0x3C), configures pin 2 open-drain low, writes 0xC3 back.
    T0 reads pin 2 (INB -> 0, T1's drive), SET pin 2 KEEP 1 (open-drain:
    release, using T1's mode), reads it (1, pull-up), OUTs 0xC3 and the two
    INB results, then SET KEEP 0 (drive low again).
    uo = [3C, C3, FE, 01]; pin 2 = Z, 0, Z, 0."""
    chip = await new_chip(dut)
    a = Asm()
    a.ldi(0, 0x3C); a.store(0, 0x40)
    a.tstart("t1")
    poll_mem_nonzero(a, 1, 0x41)
    a.ldi(3, 0xFF)
    a.inb(3, 2, 0)                 # pin 2 driven low by T1 -> 0xFE
    a.set(2, 1, KEEP)              # T1's open-drain mode -> release
    a.delay(20)
    a.ldi(1, 0)
    a.inb(1, 2, 0)                 # pulled up -> 0x01
    a.load(2, 0x41); a.out(2)
    a.out(3)
    a.out(1)
    a.delay(10)
    a.set(2, 0, KEEP)
    a.halt()
    a.label("t1")
    a.load(1, 0x40); a.out(1)
    a.set(2, 0, OD)
    a.delay(20)
    a.xori(1, 0xFF); a.store(1, 0x41)
    a.halt()
    await chip.run(a, data=[0] * 256, ext={2: 1})
    hist = await chip.wait_uo(4, timeout=3000, settle=30)
    assert hist == [0x3C, 0xC3, 0xFE, 0x01], f"uo {[hex(x) for x in hist]}, spec [3c, c3, fe, 01]"
    assert chip.pin_hist(2) == ["Z", "0", "Z", "0"], f"pin 2 {chip.pin_hist(2)}: spec Z,0,Z,0"


@cocotb.test()
async def test_thr_load_writeback_goes_to_own_thread(dut):
    """threads.md: 'Registers are not shared'; architecture.md: LOAD/LOADX
    writeback 'trails by exactly 1 cycle, into the following instruction's
    FETCH_LO' -- which, with both threads ready (rule 2, strict
    alternation), is the other thread's FETCH_LO. Both threads loop LOAD R0
    / CMPI / BNE / LOADX R2 / CMPI / BNE with different data (T0 expects
    0x55/0x66, T1 0xAA/0x99), loop bodies of 7 and 8 instructions so every
    pairing occurs. Any writeback into the wrong thread's R0/R2 fails a
    check. uo = [0x01] (both passed); 0xE0 / 0xE1 = T0 / T1 saw a foreign
    value."""
    chip = await new_chip(dut)
    data = [0] * 256
    data[0x20], data[0x21], data[0x22], data[0x23] = 0xAA, 0x55, 0x66, 0x99
    a = Asm()
    a.tstart("t1")
    a.ldi(1, 60); a.ldi(3, 0x22)
    a.label("l0")
    a.load(0, 0x21); a.cmpi(0, 0x55); a.bne("bad0")
    a.loadx(2, 3); a.cmpi(2, 0x66); a.bne("bad0")
    a.loop(1, "l0")
    poll_mem_nonzero(a, 1, 0x30)
    a.load(0, 0x30); a.out(0); a.halt()
    a.label("bad0")
    a.ldi(0, 0xE0); a.out(0); a.halt()
    a.label("t1")
    a.ldi(1, 70); a.ldi(3, 0x23)
    a.label("l1")
    a.load(0, 0x20); a.cmpi(0, 0xAA); a.bne("bad1")
    a.loadx(2, 3); a.cmpi(2, 0x99); a.bne("bad1")
    a.nop()
    a.loop(1, "l1")
    a.ldi(0, 0x01); a.store(0, 0x30); a.halt()
    a.label("bad1")
    a.ldi(0, 0xE1); a.store(0, 0x30); a.halt()
    await chip.run(a, data=data)
    hist = await chip.wait_uo(1, timeout=8000, settle=20)
    assert hist == [0x01], f"uo {[hex(x) for x in hist]}: spec [01] (e0/e1: LOAD landed in the other thread)"


@cocotb.test()
async def test_thr_reset_stops_thread1(dut):
    """threads.md: 'After reset and boot, thread 0 runs from word 0 and
    thread 1 is stopped'; a stopped thread restarts only by TSTART 'or by
    reset'. Run a program with T1 toggling pin 1, reset mid-run, boot an
    image without THREAD where every word except T0's 6 (program region and
    data region alike) is SET pin 3 push-pull high. Thread 1 running
    anywhere would drive pin 3 (or disturb pin 0). T0's SET/NOP/SET pulse
    is exactly 6 (single-thread timing) and pin 1/3 stay Z."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    spin_nops(a, "s0")
    a.label("t1")
    a.set(1, 0, PP)
    a.label("l1")
    a.set(1, 1, KEEP)
    a.set(1, 0, KEEP)
    a.jmp("l1")
    await chip.run(a)
    await chip.clk(300)
    assert len(pulses(chip, 1)) > 5, "setup: thread 1 not toggling before the reset"
    trap = Asm(); trap.set(3, 1, PP)
    tw = trap.words()[0]
    b = Asm()
    b.set(0, 0, PP)
    b.delay(10)
    b.set(0, 1, KEEP)
    b.nop()
    b.set(0, 0, KEEP)
    b.halt()
    while b.here() < 256:
        b.raw(tw)
    await chip.run(b, data=[tw & 0xFF, tw >> 8] * 256)
    await chip.clk(600)
    assert chip.pin_hist(0, 1) == ["Z", "0", "1", "0"], f"pin 0 {chip.pin_hist(0, 1)}"
    assert [w for _, w in pulses(chip, 0)] == [6], f"pulse {pulses(chip, 0)}: spec 6"
    assert chip.pin_hist(3, 1) == ["Z"], "pin 3 driven: thread 1 ran after reset"
    assert chip.pin_hist(1, 1) == ["Z"], "pin 1 driven after reset"


# ------------------------------------------------------------------- timing
@cocotb.test()
async def test_thr_strict_alternation_six_cycles(dut):
    """threads.md rule 2: 'Both ready: strict alternation, one instruction
    each. Each thread then runs one instruction every 6 cycles.' Pin timing:
    'every one of the n instructions is followed or preceded by one of the
    other thread's, so the interval grows by 3 cycles per instruction'.
    T0 loops SET1 SET0 SET1 NOP SET0 JMP on pin 0; T1 loops SET1 SET0 JMP on
    pin 1. Pin 0 pulses alternate 6 and 12 wide (n = 1, 2) with low gaps 6
    and 12; pin 1 pulses are 6 wide with 12-cycle gaps; and every pin-1 edge
    sits 3 cycles (mod 6) from every pin-0 edge (the two threads' EXECUTE
    cycles interleave).
    ASSUMPTION: SET has the same output latency on pin 0 and pin 1."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    a.label("l0")
    a.set(0, 1, KEEP); a.set(0, 0, KEEP)
    a.set(0, 1, KEEP); a.nop(); a.set(0, 0, KEEP)
    a.jmp("l0")
    a.label("t1")
    a.set(1, 0, PP)
    a.label("l1")
    a.set(1, 1, KEEP); a.set(1, 0, KEEP)
    a.jmp("l1")
    await chip.run(a)
    await chip.clk(800)
    p0, p1 = pulses(chip, 0)[2:-1], pulses(chip, 1)[2:-1]
    assert len(p0) >= 20 and len(p1) >= 20, f"too few pulses: {len(p0)}, {len(p1)}"
    w0 = [w for _, w in p0]
    assert all(w in (6, 12) for w in w0) and all(w0[i] != w0[i + 1] for i in range(len(w0) - 1)), \
        f"pin 0 widths {w0}: spec alternating 6 (SET,SET) and 12 (SET,NOP,SET)"
    g0 = [p0[i + 1][0] - (p0[i][0] + p0[i][1]) for i in range(len(p0) - 1)]
    assert sorted(set(g0)) == [6, 12], f"pin 0 low gaps {g0}: spec 6 and 12"
    assert {w for _, w in p1} == {6}, f"pin 1 widths {[w for _, w in p1]}: spec 6"
    g1 = [p1[i + 1][0] - (p1[i][0] + p1[i][1]) for i in range(len(p1) - 1)]
    assert set(g1) == {12}, f"pin 1 low gaps {g1}: spec 12 (SET0, JMP, SET1)"
    e0 = [c for c, _ in chip.pin_edges(0)][4:]
    e1 = [c for c, _ in chip.pin_edges(1)][4:]
    ph0 = {(c0 - e0[0]) % 6 for c0 in e0}
    ph1 = {(c1 - e0[0]) % 6 for c1 in e1}
    assert ph0 == {0} and ph1 == {3}, \
        f"edge phases mod 6 (pin 0 {ph0}, pin 1 {ph1}): spec pin 0 all 0, pin 1 all 3"


@cocotb.test()
async def test_thr_delay_with_busy_other_thread(dut):
    """threads.md rules 2-6 and the worked example: 'SET high, DELAY 100,
    SET low is 106 cycles alone, 112-116 cycles with a busy second thread';
    in general 'between the single-thread time + 3n and + 3n + 4' (n = 2
    here: DELAY and SET low). Exact derivation (spec_helpers.busy_finish):
    SET high commits at e; T1's instruction e+1..e+3; DELAY's first EXECUTE
    x0 = e+6 ('evaluated as usual'; DELAY 0 finishes there, otherwise it
    parks and T1 runs from e+7); 'Its timer counts every cycle from its own
    first EXECUTE cycle', so the condition holds at x0+N (the cycle a
    single-thread core would commit it, 3+N); it resumes the cycle after the
    first T1 commit that sees it and 'finishes ... in one EXECUTE cycle';
    then one T1 instruction and SET low.
    AMBIGUOUS: when x0+N is itself a T1 commit cycle (N % 3 == 0, N > 0),
    whether the latch is visible at that boundary: both values are
    accepted (e.g. N = 102: 115 or 118)."""
    chip = await new_chip(dut)
    fails = []
    seen = {}
    for (m, e) in [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0), (5, 0), (100, 0), (101, 0),
                   (102, 0), (1, 1), (3, 1), (1, 2)]:
        n = delay_cycles(m, e)
        a = Asm()
        a.set(0, 0, PP)
        a.tstart("t1")
        a.delay(20)
        a.set(0, 1, KEEP)
        a.delay(m, e)
        a.set(0, 0, KEEP)
        a.halt()
        a.label("t1")
        spin_nops(a, "s")
        await chip.run(a)
        await chip.wait_drive(0, "0", 500)
        r = await chip.wait_drive(0, "1", 500)
        f = await chip.wait_drive(0, "0", n + 300)
        g = f - r
        ok = {busy_finish(6, 6 + n, sc) + 6 for sc in (True, False)}
        single = 6 + n
        seen[n] = g
        if g not in ok or not single + 6 <= g <= single + 10:
            fails.append((n, g, sorted(ok)))
    assert not fails, f"DELAY N with a busy other thread (N, gap, spec): {fails}; all: {seen}"


@cocotb.test()
async def test_thr_parked_wait_outcome_latched_first_cycle(dut):
    """threads.md rule 4: a parked WAIT's 'pin is sampled every cycle (the
    same synchronized level a running WAIT reads) ... The first cycle its
    condition holds (pin level reached, timer expired ...) is latched,
    together with the outcome (for WAIT, met or timed out; condition met
    still wins a tie). Later changes of the pin do not undo it.' Rule 5:
    resumed, it commits 'the latched outcome'. Bound: 'once done, waits at
    most 4 more cycles'.
    T1 busy. T0: SET p0 high (cycle e), WAIT p1,1 timeout 25 (first EXECUTE
    x0 = e+6, timer expires at e+31), SET p0 low, then OUT 0x11 (met, flag
    0) or 0x22 (timed out, flag 1). Pin 1 gets a ONE-cycle pulse, visible
    to the WAIT only in cycle C (input changed after falling edge C-3,
    cleared one cycle later), swept C = e+4 .. e+36:
      * C < e+6: before the WAIT -> timeout;
      * C = e+6: met on the first EXECUTE cycle, no park, low edge e+12;
      * e+6 < C <= e+31: met (C = e+31 is the tie: met wins) although the
        pin is low again when the thread resumes;
      * C > e+31: timeout.
    Second sweep with the pin held high from C on (C = e+28 .. e+36): a
    timeout latched at e+31 is not undone by the pin being high when the
    thread resumes (C = e+32, e+33).
    Low-edge time = finishing EXECUTE + 6 (spec_helpers.busy_finish);
    AMBIGUOUS same-cycle visibility accepted both ways where it matters."""
    chip = await new_chip(dut)
    m = 25
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    a.delay(20)
    a.set(0, 1, KEEP)
    a.wait(1, 1, m, 0)
    a.set(0, 0, KEEP)
    a.beq("to")
    a.ldi(0, 0x11); a.out(0); a.halt()
    a.label("to")
    a.ldi(0, 0x22); a.out(0); a.halt()
    a.label("t1")
    spin_nops(a, "s")
    fails, res = [], []
    runs = [(c, True) for c in range(4, 37)] + [(c, False) for c in range(28, 37)]
    for (cc, pulse) in runs:
        await chip.run(a)
        await chip.wait_drive(0, "0", 500)
        r = await chip.wait_drive(0, "1", 500)
        while chip.cycle < r + cc - 3:
            await chip.clk()
        chip.set_ext(1, 1)
        await chip.clk()
        if pulse:
            chip.set_ext(1, 0)
        await chip.wait_drive(0, "0", 200)
        f = [c for c, s in chip.pin_edges(0) if s == "0" and c > r][0] - r
        hist = await chip.wait_uo(1, timeout=100, settle=5)
        x0, to = 6, 6 + m
        met = x0 <= cc <= to
        done = cc if met else to
        ok = {busy_finish(x0, done, sc) + 6 for sc in (True, False)}
        exp_o = 0x11 if met else 0x22
        res.append((cc, pulse, hex(hist[0]), f))
        # 'at most 4 more cycles' after done, then T1's instruction and SET
        # low (6); no park at all when done on the first EXECUTE cycle.
        bound = f == x0 + 6 if done == x0 else done + 7 <= f <= done + 10
        if hist != [exp_o] or f not in ok or not bound:
            fails.append((f"C=e+{cc}", "pulse" if pulse else "held", [hex(x) for x in hist],
                          f"low edge e+{f}", f"spec {hex(exp_o)} at e+{sorted(ok)}"))
    assert not fails, f"parked WAIT outcome/timing mismatches: {fails}\nall: {res}"


@cocotb.test()
async def test_thr_holding_thread_parks_when_other_becomes_ready(dut):
    """threads.md rule 3: 'A thread already holding EXECUTE (because the
    other was not ready) parks the first cycle the other becomes ready';
    rule 5: the resumed thread 'finishes the parked instruction in one
    EXECUTE cycle'; rule 6: 'otherwise the same thread continues if it is
    ready'.
    T0: SET p0 high (e), DELAY 100 -- parks at x0 = e+6 (T1 is counting
    down, ready) -- SET p0 low. T1 reaches WAIT p2,1 (never true yet) while
    T0 is parked and not ready, so T1 holds EXECUTE. At e+106 T0's DELAY is
    done; T1 parks the first cycle T0 is ready (e+106 or e+107), T0
    finishes the next cycle, then SET low follows with no T1 instruction in
    between (T1 parked): low edge at e+110 or e+111.
    Then T0 holds a WAIT p7; the harness raises p2: T1's WAIT condition is
    seen in cycle C = t+3 (architecture.md), T0 parks in C or C+1, T1
    finishes in C+1 or C+2, and its next instruction SET p3 high (no T0
    instruction in between) shows at t+7 or t+8 (single-thread: t+6).
    AMBIGUOUS: 'the first cycle the other becomes ready' -- the latch cycle
    itself or the cycle after; both accepted."""
    chip = await new_chip(dut)
    a = Asm()
    a.set(0, 0, PP)
    a.tstart("t1")
    a.set(0, 1, KEEP)
    a.delay(100)
    a.set(0, 0, KEEP)
    a.wait(7, 1)
    a.ldi(0, 0x55); a.out(0); a.halt()
    a.label("t1")
    a.set(3, 0, PP)
    a.ldi(1, 5)
    a.label("l1")
    a.loop(1, "l1")
    a.wait(2, 1)
    a.set(3, 1, KEEP)
    a.ldi(0, 0x77); a.out(0); a.halt()
    await chip.run(a)
    await chip.wait_drive(0, "0", 500)
    r = await chip.wait_drive(0, "1", 500)
    f = await chip.wait_drive(0, "0", 500)
    await chip.clk(50)
    chip.set_ext(2, 1)
    t = chip.cycle
    p3 = await chip.wait_drive(3, "1", 100) - t
    hist = await chip.wait_uo(1, timeout=200, settle=20)
    chip.set_ext(7, 1)
    hist = await chip.wait_uo(2, timeout=200, settle=20)
    assert f - r in (110, 111), (f"T0 SET/DELAY 100/SET with T1 holding a WAIT: {f - r} cycles; "
                                 f"spec 110 or 111 (106 + 3 for T1's instruction before the "
                                 f"DELAY + 1..2)")
    assert p3 in (7, 8), f"T1 SET after its WAIT at edge {p3}; spec 7 or 8 (T0 holding a WAIT parks)"
    assert hist == [0x77, 0x55], f"uo {[hex(x) for x in hist]}, spec [77, 55]"


async def _single_thread_pulses(chip, prog, n):
    await chip.run(prog)
    await chip.wait_until(lambda: len(pulses(chip, 0)) >= n, 3000, f"{n} marker pulses")
    await chip.clk(20)
    return [w for _, w in pulses(chip, 0)]


def _pulse_suite(a):
    """Marker pulses whose single-thread widths are known exactly
    (architecture.md 3 cycles/instruction, DELAY 3+N, WAIT timeout 3+N,
    LOAD 3): NOP 6, DELAY 100 106, WAIT p1 (low) timeout 9 15, LOAD 6,
    NOP NOP 9."""
    mids = [lambda: a.nop(), lambda: a.delay(100), lambda: a.wait(1, 1, 9, 0),
            lambda: a.load(1, 5), lambda: (a.nop(), a.nop())]
    for mid in mids:
        a.set(0, 1, KEEP)
        mid()
        a.set(0, 0, KEEP)
    return [6, 106, 15, 6, 9]


@cocotb.test()
async def test_thr_exact_timing_when_other_parked_or_stopped(dut):
    """threads.md rule 1: 'One thread running: identical to a single-thread
    core ... the timing in isa.md and protocol_timing.md holds exactly';
    'Firmware written for one thread keeps its timing when the other thread
    spends its time parked (waiting on a bus edge, a byte or a DELAY)'
    (a parked thread is not ready, rule 3 applies only 'while the other
    thread is ready', so T0's blocking instructions hold EXECUTE as on one
    thread). Variants for thread 1 while T0 runs the marker suite:
      parked in WAIT p2,1 (unbounded, pin low) / in DELAY 31<<15 / in SRX
      (unbounded, engine off: nothing is ever received) / HALTed / stopped
      by TSTOP while spinning / never started (T0 runs TID and TSTOP only).
    Every variant must give exactly the single-thread widths."""
    chip = await new_chip(dut)
    variants = {
        "T1 parked in WAIT": lambda a: a.wait(2, 1),
        "T1 parked in DELAY": lambda a: a.delay(31, 3),
        "T1 parked in SRX": lambda a: a.srx(0),
        "T1 HALTed": lambda a: a.halt(),
        "T1 TSTOPped": None,
        "T1 never started": None,
    }
    fails = []
    for name, t1 in variants.items():
        a = Asm()
        a.set(0, 0, PP)
        if name == "T1 never started":
            a.tid()
            a.tstop()
        else:
            a.tstart("t1")
        a.delay(40)
        if name == "T1 TSTOPped":
            a.tstop()
            a.delay(10)
        exp = _pulse_suite(a)
        a.halt()
        a.label("t1")
        if t1 is None:
            spin_nops(a, "s")
        else:
            t1(a)
            a.set(3, 1, PP)          # must never run
            a.halt()
        got = await _single_thread_pulses(chip, a, len(exp))
        if got != exp or chip.pin_hist(3, 1) != ["Z"]:
            fails.append((name, got, exp, chip.pin_hist(3, 1)))
    assert not fails, f"(variant, widths, spec, pin 3): {fails}"


# ------------------------------------------- abandoned engine instructions
def _srx_abandon_prog(D):
    a = Asm()
    fw_ser_config(a, USB_CFG)
    a.tstart("t1")
    a.delay(60)
    a.set(MK, 1, PP)
    a.delay(D)
    a.nop(); a.nop(); a.nop()
    a.tstop()
    a.ldi(0, 0x5C)
    for i in range(3):
        a.srx(0, 31, 1)                # 992 clocks
        fw_store_flag(a, 1, 2 * i)
        a.store(0, 2 * i + 1)
    a.tstart("t1r")
    a.delay(100)
    fw_report(a, 10)
    a.halt()
    a.label("t1")
    a.ldi(0, 0x5C)
    a.cmp(0, 0)
    a.srx(0)
    a.label("t1r")
    fw_store_flag(a, 1, 9)
    a.store(0, 8)
    a.halt()
    return a


@cocotb.test()
async def test_thr_abandoned_srx_takes_no_byte(dut):
    """threads.md: 'An abandoned instruction has no effect at all: no
    register, flag, byte taken from the serial engine'; rule 4: a parked
    SRX watches the engine and its condition (byte received) is latched;
    TSTOP abandons 'any parked instruction'. Rule 6 lets a latched thread
    run only at an instruction boundary, so a byte that arrives while T0's
    TSTOP is being fetched is latched by T1's SRX and then abandoned.
    T1 (flag 1, R0 0x5C) parks in SRX. T0 runs a DELAY, 3 NOPs, TSTOP, then
    three SRX of its own, and restarts T1 just after its SRX to record T1's
    (flag, R0). A USB handshake packet (bytes 0x80, 0xD2) is played at a
    swept offset s. Whatever s: the bytes T1 committed followed by the bytes
    T0 received are exactly [0x80, 0xD2] (none lost, none twice), and if T1
    did not commit, its R0 is still 0x5C and flag 1. Early s -> T1 gets
    0x80; late s -> T0 gets both; the switch point is found by bisection
    and the 7 offsets around it are all checked (one of them has the byte
    arriving during TSTOP's fetch)."""
    chip = await new_chip(dut)
    D = 400
    prog = _srx_abandon_prog(D)
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xD2])
    wave = bits_to_wave(bits, 33, tail=200, idle_pins=J)
    assert rx_wave_robust(USB_CFG, wave)[0] == [("byte", 0x80), ("byte", 0xD2), ("end", "se0")]
    cache = {}

    async def outcome(s):
        if s in cache:
            return cache[s]
        await chip.run(prog, data=[0] * 32, ext={0: J[0], 1: J[1]})
        r = await chip.wait_drive(MK, "1", 5000, "firmware ready marker")
        while chip.cycle < r + s:
            await chip.clk()
        await play_wave(chip, wave)
        got = await chip.host_read_n(10, timeout=30000)
        t0 = [(got[2 * i], got[2 * i + 1]) for i in range(3)]
        t1f, t1v = got[9], got[8]
        seq = ([t1v] if t1f == 0 else []) + [v for (f, v) in t0 if f == 0]
        assert seq == [0x80, 0xD2], \
            (f"s={s}: T1 (flag {t1f}, R0 {t1v:#04x}), T0 {[(f, hex(v)) for f, v in t0]}: bytes "
             f"{[hex(x) for x in seq]}, spec exactly [0x80, 0xD2] (a byte lost or taken twice)")
        if t1f != 0:
            assert t1v == 0x5C and t1f == 1, f"s={s}: abandoned SRX changed T1 (flag {t1f}, R0 {t1v:#04x})"
        cache[s] = "T1" if t1f == 0 else "T0"
        return cache[s]

    lo, hi = 0, 360
    assert await outcome(lo) == "T1", "byte arriving long before TSTOP was not taken by T1's parked SRX"
    assert await outcome(hi) == "T0", "byte arriving long after TSTOP was not left for T0"
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if await outcome(mid) == "T1":
            lo = mid
        else:
            hi = mid
    for s in range(hi - 3, hi + 4):
        await outcome(s)
    lst = sorted(cache.items())
    flips = sum(1 for i in range(len(lst) - 1) if lst[i][1] != lst[i + 1][1])
    assert flips == 1, f"outcome not monotonic in s: {lst}"


@cocotb.test()
async def test_thr_abandoned_stx_queues_nothing(dut):
    """threads.md: an abandoned instruction queues no 'byte ... to' the
    engine; rule 3: 'STX while the engine is full' is a blocking
    instruction; TSTOP abandons a parked one. serial_engine.md: one byte
    shifting plus one waiting; 'A byte queued after the packet has ended
    starts a new packet.' The engine is shared ('SCFG/STX/SRX/SRD from both
    threads go to the same engine'): T0 configures it (NRZ, P = 33), T1
    queues 0x35, 0xCA and blocks on 0x0F; T0 TSTOPs it ~100 cycles in (byte
    1 needs 264). The first packet is exactly 0x35 0xCA and the pins are
    released; T1's marker after the STX never shows; T0's own later STX of
    0x96 is a packet of its own."""
    chip = await new_chip(dut)
    P = 33
    cfg = SerCfg(P=P, S=16)
    a = Asm()
    fw_ser_config(a, cfg)
    a.tstart("t1")
    a.delay(100)
    a.tstop()
    a.set(MK, 1, PP)
    a.delay(42, 1)                 # 1344 clocks: packet 1 (528) is over
    a.ldi(0, 0x96)
    a.stx(0)
    fw_spin(a)
    a.label("t1")
    a.ldi(0, 0x35); a.ldi(1, 0xCA); a.ldi(2, 0x0F)
    a.stx(0); a.stx(1); a.stx(2)
    a.set(MK2, 1, PP)
    fw_spin(a)
    b1, _ = ser_tx_bits(cfg, [0x35, 0xCA])
    b2, _ = ser_tx_bits(cfg, [0x96])
    e1, e2 = expected_trace(b1, P, "Z"), expected_trace(b2, P, "Z")
    await chip.run(a)
    t0 = await tx_capture(chip, ("Z", "Z"), len(e1) + 300)
    m = tx_mismatch(chip, t0, e1, ("Z", "Z"), 300, P)
    assert m is None, f"packet 1 not exactly 0x35 0xCA (abandoned STX queued its byte?): {m}"
    t1 = await tx_capture(chip, ("Z", "Z"), len(e2) + 50)
    m = tx_mismatch(chip, t1, e2, ("Z", "Z"), 50, P)
    assert m is None, f"T0's later packet not exactly 0x96: {m}"
    assert chip.pin_hist(MK) == ["Z", "1"] and chip.pin_hist(MK2, 1) == ["Z"], \
        f"markers MK {chip.pin_hist(MK)} MK2 {chip.pin_hist(MK2, 1)}: spec MK set, MK2 never (STX abandoned)"
