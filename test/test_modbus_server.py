# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test of firmware/protocols/modbus_server.asm against a
Modbus RTU client model written from "Modbus over Serial Line" v1.02 and
the Modbus application protocol v1.1b3.

The bus is a half-duplex RS-485 pair through ideal transceivers: when the
chip's DE (pin 0) is high, the line carries its TX (pin 2); otherwise the
client's. The chip's RX (pin 3) sees the line, so it also hears itself.
The client computes CRC-16/MODBUS here (not from the firmware), sends
19200 8N2 frames, and reads a reply until 3.5 characters of silence,
decoding each character at bit centres. It checks the reply's CRC, that
the chip drives the line only while it is replying (DE), and every
documented case: reads, writes, exception codes 01/02/03, broadcast, a
foreign address, a bad CRC, and a frame broken by a gap longer than 1.5
characters.
"""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "modbus_server.asm"
DE, TX, RX = 0, 2, 3
BIT = 2604               # 19200 baud at 50 MHz
CHAR = 11 * BIT          # 8N2
ADDR = 0x11
REGS0 = [0x1234, 0x0001, 0xABCD, 0x0000, 0xFFFF, 0x8000, 0x002A, 0x55AA]


def crc16(data):
    """CRC-16/MODBUS: reflected poly 0xA001, init 0xFFFF; sent low byte first."""
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def frame(*body):
    c = crc16(body)
    return list(body) + [c & 0xFF, c >> 8]


class Bus:
    def __init__(self, dut, host_bits):
        self.dut, self.host = dut, host_bits
        self.client = 1
        self.level = 1
        self.t = 0
        self.chip_drive_without_de = 0
        self.de_cycles = 0

    def chip_tx(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        de = (oe >> DE) & 1 and (out >> DE) & 1
        tx = (out >> TX) & 1 if (oe >> TX) & 1 else 1
        return de, tx

    async def run(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.t += 1
            de, tx = self.chip_tx()
            if de:
                self.de_cycles += 1
            self.level = tx if de else self.client
            self.dut.uio_in.value = (self.host & ~(1 << RX)) | (self.level << RX)


async def send(bus, data, gap_after=None):
    """8N2 characters back to back; gap_after = (index, cycles) inserts silence."""
    for i, b in enumerate(data):
        for v in [0] + [(b >> k) & 1 for k in range(8)] + [1, 1]:
            bus.client = v
            await ClockCycles(bus.dut.clk, BIT)
        if gap_after and gap_after[0] == i:
            await ClockCycles(bus.dut.clk, gap_after[1])


async def receive(bus, first_timeout=40 * CHAR):
    """Characters until 3.5 characters of silence; [] if nothing comes."""
    out, waited = [], 0
    while True:
        limit = first_timeout if not out else int(3.5 * CHAR)
        while bus.level == 1:
            await RisingEdge(bus.dut.clk)
            waited += 1
            if waited > limit:
                return out
        start, bits = bus.t, []
        for k in range(11):
            while bus.t < start + BIT // 2 + k * BIT:
                await RisingEdge(bus.dut.clk)
            bits.append(bus.level)
        assert bits[0] == 0 and bits[9] == 1 and bits[10] == 1, f"framing error in reply char {len(out)}: {bits}"
        out.append(sum(bits[1 + i] << i for i in range(8)))
        while bus.t < start + 11 * BIT - BIT // 4:
            await RisingEdge(bus.dut.clk)
        waited = 0


async def transact(bus, req, expect_reply=True, gap_after=None):
    await ClockCycles(bus.dut.clk, 4 * CHAR)        # >= 3.5 characters before a frame
    before = bus.de_cycles
    await send(bus, req, gap_after)
    rep = await receive(bus)
    if not expect_reply:
        assert rep == [] and bus.de_cycles == before, f"unexpected reply {rep}"
        return None
    assert rep, "no reply"
    assert crc16(rep) == 0, f"reply CRC wrong: {[hex(x) for x in rep]}"
    return rep[:-2]


def rd(start, qty, addr=ADDR):
    return frame(addr, 0x03, start >> 8, start & 0xFF, qty >> 8, qty & 0xFF)


def wr(reg, val, addr=ADDR):
    return frame(addr, 0x06, reg >> 8, reg & 0xFF, val >> 8, val & 0xFF)


def regs_of(rep):
    assert rep[:2] == [ADDR, 3] and rep[2] == len(rep) - 3, rep
    return [rep[3 + 2 * i] << 8 | rep[4 + 2 * i] for i in range(rep[2] // 2)]


@cocotb.test()
async def test_modbus_server(dut):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    uio = await T.reset_and_boot(dut, [img[i] | img[i + 1] << 8 for i in range(0, len(img), 2)])
    bus = Bus(dut, uio)
    cocotb.start_soon(bus.run())

    assert regs_of(await transact(bus, rd(0, 8))) == REGS0
    assert regs_of(await transact(bus, rd(2, 1))) == [0xABCD]
    req = wr(5, 0xBEEF)
    assert await transact(bus, req) == req[:-2], "06 must echo the request"
    assert regs_of(await transact(bus, rd(4, 3))) == [0xFFFF, 0xBEEF, 0x002A]
    # exceptions
    assert await transact(bus, rd(6, 3)) == [ADDR, 0x83, 0x02], "start + quantity beyond register 7"
    assert await transact(bus, rd(9, 1)) == [ADDR, 0x83, 0x02]
    assert await transact(bus, rd(0, 0)) == [ADDR, 0x83, 0x03], "quantity 0"
    assert await transact(bus, rd(0, 200)) == [ADDR, 0x83, 0x03], "quantity > 125"
    assert await transact(bus, wr(8, 1)) == [ADDR, 0x86, 0x02]
    assert await transact(bus, frame(ADDR, 0x10, 0, 0, 0, 1, 2, 0, 1)) == [ADDR, 0x90, 0x01], "function 16 unsupported"
    # silent cases
    await transact(bus, rd(0, 1, addr=0x12), expect_reply=False)          # someone else's
    # CRC errors chosen so the residue is nonzero in only one byte: the
    # firmware must check both halves of it
    for e_lo, e_hi in ((0x00, 0x0C), (0x03, 0x40)):
        bad = rd(0, 1)
        bad[-2] ^= e_lo
        bad[-1] ^= e_hi
        await transact(bus, bad, expect_reply=False)
    await transact(bus, rd(0, 1), expect_reply=False, gap_after=(2, 2 * CHAR))  # gap > 1.5 chars
    await transact(bus, wr(1, 0x7777, addr=0), expect_reply=False)       # broadcast write
    assert regs_of(await transact(bus, rd(0, 2))) == [0x1234, 0x7777], "broadcast write done"
    await transact(bus, rd(0, 2, addr=0), expect_reply=False)            # broadcast read: never answered
    # a gap of 1 character (< 1.5) inside a frame is fine
    assert regs_of(await transact(bus, rd(3, 1), gap_after=(3, CHAR))) == [0x0000]
    dut._log.info(f"Modbus RTU server: all cases correct; DE high {bus.de_cycles} cycles in total")
