# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end protocol test: the 500 kbit/s CAN 2.0A receiver on the
serial engine (firmware/protocols/can_rx_engine.asm) on the RTL, fed by
the same independent CAN transmitter node as test_can_rx.py (its own
CRC-15 and stuffing, test_can.py's model) at 100 cycles a bit, nominal
and +-1%.

Besides the transmitter's own check (ACK dominant at its 75% sample
point), every cycle the chip drives the bus is recorded: the ACK must lie
inside the ACK slot, give or take the loop delay, and the chip must not
drive anywhere else.
"""

import os
import random

import cocotb
from cocotb.triggers import ClockCycles

import test_can_rx as R

ASM = R.Path(os.environ.get("CAN_RX_ENGINE_ASM") or
             R.Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "can_rx_engine.asm")
BIT = 100


class Node(R.CanTxNode):
    def __init__(self, dut, host_bits):
        super().__init__(dut, host_bits)
        self.driven = []                    # cycles (from t0) the chip drove dominant

    async def run(self):
        while True:
            await R.RisingEdge(self.dut.clk)
            self.t += 1
            chip = self.chip_level()
            bus = self.drive() & chip
            self.hist = self.hist[1:] + [bus]
            self.dut.uio_in.value = (self.host & ~(1 << R.RX)) | (self.hist[0] << R.RX)
            if self.bits is not None:
                if chip == 0:
                    self.driven.append(self.t - self.t0)
                if self.ack_idx is not None and self.t - self.t0 == self.ack_idx * self.bit + self.bit * 3 // 4:
                    self.acked = (bus == 0)

    async def send(self, ident, data, bit=BIT, fault=None):
        """fault: as test_can_rx.frame_raw, or ('crc', k) flips CRC bit k
        (0 = first sent), ('ackdelim',) / ('eof', k) make that tail bit
        dominant."""
        self.driven = []
        if fault is None or isinstance(fault, str):
            return await super().send(ident, data, bit=bit, fault=fault)
        bits = R.frame_bits(ident, data)
        tail = [1, 1, 1] + [1] * 7
        if fault[0] == "crc":
            bits[19 + 8 * len(data) + fault[1]] ^= 1
        elif fault[0] == "ackdelim":
            tail[2] = 0
        else:
            tail[3 + fault[1]] = 0
        raw = R.stuff(bits)
        await ClockCycles(self.dut.clk, 12 * 1000)
        self.bits, self.bit, self.ack_idx, self.acked = raw + tail, bit, len(raw) + 1, None
        self.t0 = self.t + 1
        await ClockCycles(self.dut.clk, len(self.bits) * bit + 10)
        self.bits = None


def tail_class(ident, data):
    """Where the stuff bit between CRC bit 12 and the delimiter falls, if
    any: 'none', 'c13' (before CRC bit 13), 'c14', 'end' (after CRC bit 14)."""
    bits = R.frame_bits(ident, data)
    c12 = 19 + 8 * len(data) + 12
    lvl, run = 1, 0
    for k, b in enumerate(bits[:c12 + 3]):
        if run == 5:
            lvl, run = 1 - lvl, 1
            if k == c12 + 1:
                return "c13"
            if k == c12 + 2:
                return "c14"
        if b == lvl:
            run += 1
        else:
            lvl, run = b, 1
    return "end" if run == 5 else "none"


def frames_by_tail(seed):
    """One random frame per tail class, D cycling through 0-8."""
    rng, out = R.random.Random(seed), {}
    while len(out) < 4:
        data = [rng.randrange(256) for _ in range(len(out) * 3 % 9)]
        f = (rng.randrange(2048), data)
        out.setdefault(tail_class(*f), f)
    return [out[k] for k in ("none", "c13", "c14", "end")]


async def boot(dut):
    prog = R.assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    words = [img[i] | (img[i + 1] << 8) for i in range(0, len(img), 2)]
    uio = await R.T.reset_and_boot(dut, words)
    node = Node(dut, uio)
    cocotb.start_soon(node.run())
    await ClockCycles(dut.clk, 20)
    return node


async def receive_and_check(dut, node, ident, data, bit=BIT):
    await node.send(ident, data, bit=bit)
    st = await node.recv()
    assert st == 0, f"ID {ident:#x} at {bit} cycles/bit: status {st} ({R.STATUS.get(st)})"
    got = [await node.recv() for _ in range(3 + len(data))]
    assert (got[0] << 8 | got[1], got[2], got[3:]) == (ident, len(data), data), \
        f"received ID {got[0] << 8 | got[1]:#x} DLC {got[2]} data {[hex(x) for x in got[3:]]}"
    assert node.acked, f"ID {ident:#x}: the chip did not ACK a good frame"
    # the ACK: one contiguous stretch inside the slot (loop delay: the
    # chip sees the bus LOOP_DELAY + 2 cycles late, so it may run over by
    # that much), nothing driven anywhere else
    slot = node.ack_idx * bit
    d = node.driven
    dut._log.info(f"ID {ident:#x} D={len(data)} bit={bit}: ACK driven {d[0] - slot}..{d[-1] - slot} "
                  f"of the slot")
    assert d == list(range(d[0], d[-1] + 1)), "ACK not one contiguous stretch"
    assert slot <= d[0] and d[-1] < slot + bit + R.LOOP_DELAY + 2 + 10, \
        f"ACK at {d[0] - slot}..{d[-1] - slot}, slot is 0..{bit - 1}"


@cocotb.test()
async def test_can_engine_frames(dut):
    """Frames of 0-8 bytes, incl. stuffing-heavy ones and every stuff
    position around the CRC end: decoded exactly, ACKed in the slot."""
    node = await boot(dut)
    rng = random.Random(7)
    frames = [(0x123, [0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88]),
              (0x000, [0x00] * 8), (0x7FF, [0xFF] * 3), (0x2A5, []),
              (0x0F0, [rng.randrange(256) for _ in range(6)])]
    frames += [(rng.randrange(2048), [rng.randrange(256) for _ in range(rng.randrange(9))])
               for _ in range(12)]
    for ident, data in frames + frames_by_tail(1) + frames_by_tail(2):
        await receive_and_check(dut, node, ident, data)


@cocotb.test()
async def test_can_engine_clock_tolerance(dut):
    """Transmitters 1% slow and 1% fast (101 and 99 cycles per bit)."""
    node = await boot(dut)
    for bit in (101, 99):
        await receive_and_check(dut, node, 0x3C5, [0xF0, 0x0F, 0x00, 0xFF, 0x5A], bit=bit)
        await receive_and_check(dut, node, 0x000, [0x00] * 8, bit=bit)
        for ident, data in frames_by_tail(bit):
            await receive_and_check(dut, node, ident, data, bit=bit)


@cocotb.test()
async def test_can_engine_errors(dut):
    """Bad frames are reported: CRC error (2) at the first, a middle, the
    last checked-on-arrival and both trailing CRC bits, stuff error (1),
    dominant CRC delimiter (3) -- none of them ACKed, the bus never
    driven; dominant ACK delimiter or EOF bit (3), after the ACK. A good
    frame after them is received."""
    node = await boot(dut)
    faults = [(("crc", k), 2) for k in (0, 5, 12, 13, 14)]
    faults += [("crc", 2), ("stuff", 1), ("delim", 3)]
    for ident, data in frames_by_tail(3):
        for fault, want in faults:
            await node.send(ident, data, fault=fault)
            st = await node.recv()
            assert st == want, f"{ident:#x} {fault}: status {st} ({R.STATUS.get(st)}), want {want}"
            assert not node.acked, f"{ident:#x} {fault}: a bad frame was ACKed"
            assert not node.driven, f"{ident:#x} {fault}: the chip drove the bus"
    for fault in [("ackdelim",)] + [("eof", k) for k in (0, 3, 6)]:
        await node.send(0x155, [0xAB, 0xCD], fault=fault)
        st = await node.recv()
        assert st == 3, f"{fault}: status {st} ({R.STATUS.get(st)}), want 3"
    await receive_and_check(dut, node, 0x155, [0xAB, 0xCD])
