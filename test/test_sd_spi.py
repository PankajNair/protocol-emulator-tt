# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test of firmware/protocols/sd_spi.asm against an SD card
model in SPI mode, written from the SD Physical Layer Simplified
Specification (chapter 7).

The card samples MOSI on SCLK rising edges and changes MISO after falling
edges (mode 0). It requires at least 74 clocks with CS high before the
first command. Every command must be a well-formed 6-byte frame with a
correct CRC7 and end bit, which the model checks (stricter than a real
card, which checks only CMD0 and CMD8). The model answers after 1-8 bytes
(N_CR). It implements:
- CMD0 to idle;
- CMD8 with its R7 echo;
- CMD55/ACMD41, busy for a few rounds;
- CMD58 with the OCR (CCS for SDHC, or SDSC with byte addresses, which
  must be multiples of 512);
- CMD17: R1, a wait of 1-300 bytes (N_AC), token 0xFE, 512 data bytes and
  their CRC16, computed here.
The host side streams block numbers in and checks every data byte and
the status the firmware reports, including a deliberately corrupted CRC.
"""

import random
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "sd_spi.asm"
MOSI, MISO, SCLK, CS = 0, 1, 2, 3


def crc7(data):
    c = 0
    for b in data:
        for i in range(7, -1, -1):
            fb = ((c >> 6) & 1) ^ ((b >> i) & 1)
            c = (c << 1) & 0x7F
            if fb:
                c ^= 0x09
    return c


def crc16(data):
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def block_data(n):
    r = random.Random(n)
    return [r.randrange(256) for _ in range(512)]


class Card:
    def __init__(self, dut, sdhc=True, busy_rounds=3, seed=1):
        self.dut, self.sdhc, self.busy = dut, sdhc, busy_rounds
        self.rng = random.Random(seed)
        self.miso = 1
        self.errors = []
        self.clocks_cs_high = 0
        self.started = False
        self.idle = False
        self.app = False
        self.outq = []
        self.corrupt_next = False
        self.reads = []

    def pins(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        g = lambda p: (out >> p) & 1 if (oe >> p) & 1 else 1  # noqa: E731
        return g(CS), g(SCLK), g(MOSI)

    def respond(self, *bytes_, ncr=None):
        ncr = self.rng.randint(1, 8) if ncr is None else ncr
        self.outq += [0xFF] * ncr + list(bytes_)

    def command(self, f):
        if f[0] >> 6 != 0b01 or f[5] & 1 != 1 or f[5] >> 1 != crc7(f[:5]):
            self.errors.append(f"bad command frame {[hex(x) for x in f]}")
            return
        idx, arg = f[0] & 0x3F, int.from_bytes(bytes(f[1:5]), "big")
        if not self.started:
            if self.clocks_cs_high < 74:
                self.errors.append(f"only {self.clocks_cs_high} clocks with CS high before the first command")
            self.started = True
        r1 = 0x01 if self.idle else 0x00
        if self.app:
            self.app = False
            if idx == 41:
                if not arg & (1 << 30):
                    self.errors.append("ACMD41 without HCS")
                self.busy -= 1
                if self.busy <= 0:
                    self.idle = False
                self.respond(0x01 if self.idle else 0x00)
                return
        if idx == 0:
            self.idle = True
            self.respond(0x01)
        elif idx == 8:
            self.respond(r1, 0x00, 0x00, arg >> 8 & 0x0F, arg & 0xFF)
        elif idx == 55:
            self.app = True
            self.respond(r1)
        elif idx == 58:
            self.respond(r1, 0xC0 if self.sdhc else 0x80, 0xFF, 0x80, 0x00)
        elif idx == 17:
            if self.idle:
                self.respond(0x04)       # illegal command while initialising
                return
            if self.sdhc:
                blk = arg
            else:
                if arg % 512:
                    self.respond(0x20)   # address error
                    return
                blk = arg // 512
            data = block_data(blk)
            c = crc16(data)
            if self.corrupt_next:
                c ^= 0x0100
                self.corrupt_next = False
            self.reads.append(blk)
            self.respond(0x00)
            self.outq += [0xFF] * self.rng.randint(1, 300) + [0xFE] + data + [c >> 8, c & 0xFF]
        else:
            self.respond(0x04)

    async def run(self, bus):
        prev_sclk, prev_cs, rx, nbits, frame = 0, 1, 0, 0, []
        cur_out, out_bits = 0xFF, 0
        while True:
            await RisingEdge(self.dut.clk)
            cs, sclk, mosi = self.pins()
            if cs:
                if sclk and not prev_sclk:
                    self.clocks_cs_high += 1
                prev_sclk, prev_cs = sclk, cs
                nbits = 0
                self.miso = 1
                continue
            if prev_cs:                              # CS just fell: first bit out now
                prev_cs = 0
                cur_out = self.outq.pop(0) if self.outq else 0xFF
                self.miso = (cur_out >> 7) & 1
                cur_out = (cur_out << 1) & 0xFF
                out_bits = 7
            if sclk and not prev_sclk:               # rising: sample
                rx = (rx << 1 | mosi) & 0xFF
                nbits += 1
                if nbits == 8:
                    nbits = 0
                    if frame or rx >> 6 == 0b01:
                        frame.append(rx)
                        if len(frame) == 6:
                            self.command(frame)
                            frame = []
            if not sclk and prev_sclk:               # falling: next MISO bit
                if out_bits == 0:
                    cur_out = self.outq.pop(0) if self.outq else 0xFF
                    out_bits = 8
                self.miso = (cur_out >> 7) & 1
                cur_out = (cur_out << 1) & 0xFF
                out_bits -= 1
            prev_sclk = sclk


class Bus:
    """uio_in: host handshake bits and the card's MISO."""

    def __init__(self, dut, host_bits, card):
        self.dut, self.host, self.card = dut, host_bits, card

    async def run(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.dut.uio_in.value = (self.host & ~(1 << MISO)) | (self.card.miso << MISO)

    async def _go(self, level, status, max_cycles):
        self.host = (self.host | (1 << T.HOST_GO_BIT)) if level else (self.host & ~(1 << T.HOST_GO_BIT))
        await T.wait_host_status(self.dut, status, max_cycles=max_cycles)

    async def recv(self, max_cycles=3_000_000):
        await self._go(1, 1, max_cycles)
        v = int(self.dut.uo_out.value)
        await self._go(0, 0, 1000)
        return v

    async def send(self, b):
        self.dut.ui_in.value = b
        await self._go(1, 1, 3_000_000)
        await self._go(0, 0, 1000)


async def start(dut, sdhc):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    uio = await T.reset_and_boot(dut, [img[i] | img[i + 1] << 8 for i in range(0, len(img), 2)])
    card = Card(dut, sdhc=sdhc)
    bus = Bus(dut, uio, card)
    cocotb.start_soon(card.run(bus))
    cocotb.start_soon(bus.run())
    return card, bus


async def read_block(bus, n):
    for b in n.to_bytes(4, "big"):
        await bus.send(b)
    data = [await bus.recv() for _ in range(512)]
    return data, await bus.recv()


async def sd(dut, sdhc):
    card, bus = await start(dut, sdhc)
    status = await bus.recv()
    ocr = await bus.recv()
    assert status == 0, f"start-up failed with status {status}; card errors {card.errors}"
    assert ocr == (0xC0 if sdhc else 0x80)
    for n in (0, 7, 1000):
        data, st = await read_block(bus, n)
        assert st == 0, f"block {n}: status {st}"
        assert data == block_data(n), f"block {n}: data differs"
    card.corrupt_next = True
    data, st = await read_block(bus, 3)
    assert st == 6, f"corrupted CRC reported as status {st}"
    assert card.reads == [0, 7, 1000, 3]
    assert not card.errors, card.errors
    dut._log.info(f"SD ({'SDHC' if sdhc else 'SDSC'}): start-up, 3 blocks read and checked, bad CRC detected")


@cocotb.test()
async def test_sd_spi_sdhc(dut):
    await sd(dut, True)


@cocotb.test()
async def test_sd_spi_sdsc(dut):
    await sd(dut, False)
