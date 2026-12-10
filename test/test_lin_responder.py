# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test of firmware/protocols/lin_responder.asm against a LIN
commander model written from the LIN 2.x specification.

The bus is wired-AND (dominant = 0): the commander's TX and the chip's TX
(pin 2, through an ideal transceiver) both pull it, and the chip's RX
(pin 3) sees the bus. The commander sends headers -- break of 13
dominant bits, delimiter, sync 0x55, protected identifier with the two
parity bits computed here from the spec, not taken from the firmware --
and then either sends a response (data + enhanced checksum) or listens
for the chip's. Every byte on the bus is decoded by a centre-sampling
8N1 receiver; the chip's bits are checked against the nominal bit time.
"""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "lin_responder.asm"
TX, RX = 2, 3
BIT = 2604   # 19200 baud at 50 MHz


def pid(ident):
    """LIN protected identifier: P0 = ID0^ID1^ID2^ID4, P1 = !(ID1^ID3^ID4^ID5)."""
    b = [(ident >> i) & 1 for i in range(6)]
    p0 = b[0] ^ b[1] ^ b[2] ^ b[4]
    p1 = 1 - (b[1] ^ b[3] ^ b[4] ^ b[5])
    return ident | p0 << 6 | p1 << 7


def checksum(p, data):
    """Enhanced checksum: inverted sum with carry wrap-around over PID and data."""
    s = p
    for d in data:
        s += d
        if s > 0xFF:
            s -= 0xFF
    return (~s) & 0xFF


class Bus:
    def __init__(self, dut, host_bits):
        self.dut, self.host = dut, host_bits
        self.cmd = 1          # commander's TX
        self.level = 1
        self.chip_low_cycles = 0
        self.log = []         # (cycle, level) changes
        self.t = 0

    def chip(self):
        oe = (int(self.dut.uio_oe.value) >> TX) & 1
        return (int(self.dut.uio_out.value) >> TX) & 1 if oe else 1

    async def run(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.t += 1
            c = self.chip()
            if not c:
                self.chip_low_cycles += 1
            lvl = self.cmd & c
            if lvl != self.level:
                self.log.append((self.t, lvl))
                self.level = lvl
            self.dut.uio_in.value = (self.host & ~(1 << RX)) | (lvl << RX)


async def send_byte(bus, b):
    for v in [0] + [(b >> i) & 1 for i in range(8)] + [1]:
        bus.cmd = v
        await ClockCycles(bus.dut.clk, BIT)


async def header(bus, p):
    bus.cmd = 0
    await ClockCycles(bus.dut.clk, 13 * BIT)      # break
    bus.cmd = 1
    await ClockCycles(bus.dut.clk, BIT)           # delimiter
    await send_byte(bus, 0x55)
    await send_byte(bus, p)


async def receive(bus, n, timeout_bits=20):
    """Decode n bytes from the bus (commander listening); None on timeout."""
    out = []
    for _ in range(n):
        waited = 0
        while bus.level == 1:
            await RisingEdge(bus.dut.clk)
            waited += 1
            if waited > timeout_bits * BIT:
                return None
        start = bus.t
        bits = []
        for k in range(10):
            target = start + BIT // 2 + k * BIT
            while bus.t < target:
                await RisingEdge(bus.dut.clk)
            bits.append(bus.level)
        assert bits[0] == 0 and bits[9] == 1, f"framing error in response byte {len(out)}: {bits}"
        out.append(sum(bits[1 + i] << i for i in range(8)))
        while bus.t < start + 10 * BIT - BIT // 4:   # to the end of the stop bit
            await RisingEdge(bus.dut.clk)
    return out


async def publish(bus, ident, data, good=True):
    p = pid(ident)
    await header(bus, p)
    cs = checksum(p, data) ^ (0 if good else 0x01)
    for b in data + [cs]:
        await send_byte(bus, b)
    await ClockCycles(bus.dut.clk, 2 * BIT)


async def request(bus, ident, n):
    p = pid(ident)
    before = bus.chip_low_cycles
    await header(bus, p)
    assert bus.chip_low_cycles == before, "chip drove the bus during the header"
    got = await receive(bus, n + 1)
    await ClockCycles(bus.dut.clk, 2 * BIT)
    if got is None:
        return None
    assert got[-1] == checksum(p, got[:-1]), f"bad checksum from chip: {got}"
    return got[:-1]


@cocotb.test()
async def test_lin_responder(dut):
    prog = assembler.assemble_file(ASM)
    for w in prog.warnings:
        dut._log.info(f"asm: {w}")
    img = prog.image()
    img += [0] * (len(img) % 2)
    uio = await T.reset_and_boot(dut, [img[i] | img[i + 1] << 8 for i in range(0, len(img), 2)])
    bus = Bus(dut, uio)
    cocotb.start_soon(bus.run())
    await ClockCycles(dut.clk, 5 * BIT)
    assert pid(0x10) == 0x50 and pid(0x11) == 0x11

    assert await request(bus, 0x11, 2) == [0x00, 0x00], "initial data"
    await publish(bus, 0x10, [0x12, 0x34])
    assert await request(bus, 0x11, 2) == [0x12, 0x34]
    await publish(bus, 0x10, [0x99, 0x98], good=False)       # bad checksum: dropped
    assert await request(bus, 0x11, 2) == [0x12, 0x34]
    await publish(bus, 0x10, [0x00, 0xFF])                   # 9 dominant bits in a byte: not a break
    assert await request(bus, 0x11, 2) == [0x00, 0xFF]
    before = bus.chip_low_cycles
    assert await request(bus, 0x22, 2) is None, "answered an ID it does not own"
    assert bus.chip_low_cycles == before
    assert await request(bus, 0x11, 2) == [0x00, 0xFF]
    # Another node's frame whose data looks like a header for us: 0x00 (9
    # dominant bits, not a break), 0x55, our subscribe PID, data and its
    # checksum. A node that took 9 dominant bits for a break would accept
    # it; ours must not (break >= 11 bits).
    fake = [0x00, 0x55, pid(0x10), 0xDE, 0xAD]
    fake.append(checksum(pid(0x10), [0xDE, 0xAD]))
    await publish(bus, 0x22, fake)
    assert await request(bus, 0x11, 2) == [0x00, 0xFF], "a data byte was taken for a break"
    dut._log.info("LIN responder: subscribe, publish, checksum reject, foreign ID ignored, no false break")
