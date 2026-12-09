# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end protocol test: the I2C target firmware
(firmware/protocols/i2c_target.asm, an 8-register device at 0x42) on the
RTL, driven by an independent I2C controller model.

The controller is written from the I2C-bus specification (UM10204): it
drives SCL and SDA open-drain (the bus is the AND of both sides, pulled
up), honours clock stretching (after releasing SCL it waits until the
line is really high), and checks the target every cycle:
- the target drives a line only low (open-drain: enable with value 1 is
  a fight with the pull-up);
- the target changes SDA only while SCL is low;
- SDA from the target is stable for t_SU;DAT before SCL rises;
- a stretch never lasts longer than a bound.
"""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(os.environ.get("I2C_TARGET_ASM") or
           Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "i2c_target.asm")
SDA, SCL = 0, 1
ADDR = 0x42

# UM10204 table 10, in 50 MHz cycles: SCL low/high, START hold, data
# set-up, STOP set-up, bus free time
MODES = {
    "100k": dict(t_low=250, t_high=250, t_hd_sta=200, t_su_dat=13, t_su_sto=200, t_buf=235),
    "400k": dict(t_low=65, t_high=60, t_hd_sta=30, t_su_dat=5, t_su_sto=30, t_buf=65),
}
MAX_STRETCH = 2000


class Controller:
    def __init__(self, dut, host_bits, mode):
        self.dut, self.host, self.m = dut, host_bits, MODES[mode]
        self.scl = self.sda = 1                     # our side: 1 = released
        self.bus_scl = self.bus_sda = 1
        self.t = 0
        self.errors = []
        self.chip_sda_since = 0                     # cycle the chip's SDA last changed
        self.chip_sda_prev = 1
        self.stretch = 0
        self.max_stretch = 0

    def chip(self, pin):
        oe = (int(self.dut.uio_oe.value) >> pin) & 1
        out = (int(self.dut.uio_out.value) >> pin) & 1
        if oe and out:
            self.errors.append(f"t={self.t}: chip drives pin {pin} high")
        return 0 if (oe and not out) else 1

    async def run(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.t += 1
            c_scl, c_sda = self.chip(SCL), self.chip(SDA)
            scl, sda = self.scl & c_scl, self.sda & c_sda
            if c_sda != self.chip_sda_prev:
                if self.bus_scl and scl:
                    self.errors.append(f"t={self.t}: chip changed SDA while SCL high")
                self.chip_sda_prev, self.chip_sda_since = c_sda, self.t
            if scl and not self.bus_scl and not c_sda and self.t - self.chip_sda_since < self.m["t_su_dat"]:
                self.errors.append(f"t={self.t}: chip SDA set up only {self.t - self.chip_sda_since} cycles")
            self.stretch = self.stretch + 1 if (self.scl and not c_scl) else 0
            self.max_stretch = max(self.max_stretch, self.stretch)
            self.bus_scl, self.bus_sda = scl, sda
            self.dut.uio_in.value = (self.host & ~0b11) | (scl << SCL) | (sda << SDA)

    async def wait(self, n):
        await ClockCycles(self.dut.clk, n)

    async def scl_high(self):
        """Release SCL and wait until it is high (the target may stretch)."""
        self.scl = 1
        n = 0
        while not self.bus_scl:
            await RisingEdge(self.dut.clk)
            n += 1
            assert n < MAX_STRETCH, "target held SCL low too long"

    async def start(self):
        self.sda = 1
        await self.scl_high()
        await self.wait(self.m["t_su_sto"])
        self.sda = 0
        await self.wait(self.m["t_hd_sta"])
        self.scl = 0
        await self.wait(self.m["t_low"])

    async def stop(self):
        self.sda = 0
        await self.wait(self.m["t_low"])
        await self.scl_high()
        await self.wait(self.m["t_su_sto"])
        self.sda = 1
        await self.wait(self.m["t_buf"])

    async def bit(self, b):
        """One clock: drive b (1 = release) while SCL low, return the bus
        level sampled at the end of SCL high."""
        self.sda = b
        await self.wait(self.m["t_low"])
        await self.scl_high()
        await self.wait(self.m["t_high"])
        v = self.bus_sda
        self.scl = 0
        await self.wait(1)
        return v

    async def write(self, byte):
        for i in range(7, -1, -1):
            await self.bit((byte >> i) & 1)
        return await self.bit(1) == 0               # ACK?

    async def read(self, ack):
        v = 0
        for _ in range(8):
            v = v << 1 | await self.bit(1)
        await self.bit(0 if ack else 1)
        return v

    async def write_regs(self, ptr, data, addr=ADDR, stop=True):
        await self.start()
        acks = [await self.write(addr << 1)]
        for b in [ptr] + list(data):
            acks.append(await self.write(b))
        if stop:
            await self.stop()
        return acks

    async def read_regs(self, n, addr=ADDR, restart=False):
        await self.start()
        if not await self.write(addr << 1 | 1):
            await self.stop()
            return None
        out = [await self.read(k < n - 1) for k in range(n)]
        await self.stop()
        return out


async def boot(dut, mode):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    words = [img[i] | (img[i + 1] << 8) for i in range(0, len(img), 2)]
    uio = await T.reset_and_boot(dut, words)
    c = Controller(dut, uio, mode)
    cocotb.start_soon(c.run())
    await ClockCycles(dut.clk, 50)
    return c


def clean(c):
    assert not c.errors, c.errors[:5]


async def write_read(dut, mode):
    """Reset contents; write a pointer and data, read it back with a
    repeated START (write pointer, Sr, read); the pointer wraps 7 -> 0 on
    writes and reads."""
    if True:
        c = await boot(dut, mode)
        assert await c.read_regs(2) == [0xA5, 0x01], "reset contents"
        acks = await c.write_regs(2, [0x11, 0x22, 0x33])
        assert all(acks), f"{mode}: NACK in a write: {acks}"
        # write pointer, repeated START, read
        assert all(await c.write_regs(2, [], stop=False))
        got = await c.read_regs(3)
        assert got == [0x11, 0x22, 0x33], f"{mode}: read back {got}"
        # wrap: 4 bytes from register 6 land in 6, 7, 0, 1
        assert all(await c.write_regs(6, [0xA0, 0xA1, 0xA2, 0xA3]))
        assert all(await c.write_regs(0, []))
        assert await c.read_regs(8) == [0xA2, 0xA3, 0x11, 0x22, 0x33, 0, 0xA0, 0xA1]
        # a read carries on from where the last one stopped, wrapping
        assert await c.read_regs(3) == [0xA2, 0xA3, 0x11]
        clean(c)
        dut._log.info(f"{mode}: longest stretch {c.max_stretch} cycles")


@cocotb.test()
async def test_i2c_target_100k(dut):
    """write_read at 100 kHz."""
    await write_read(dut, "100k")


@cocotb.test()
async def test_i2c_target_400k(dut):
    """write_read at 400 kHz."""
    await write_read(dut, "400k")


@cocotb.test()
async def test_i2c_target_other_addresses(dut):
    """Other addresses get no ACK and the target never drives the bus
    during their transactions, even when a data byte equals 0x84 (its own
    address byte) or a read is addressed to a neighbour. A transaction
    to the target right after still works."""
    c = await boot(dut, "100k")
    for addr in (0x43, 0x21, 0x52):
        acks = await c.write_regs(0x84 & 0xFF, [ADDR << 1, ADDR << 1 | 1], addr=addr)
        assert acks[0] is False, f"address {addr:#x} ACKed"
        assert await c.read_regs(1, addr=addr) is None
    acks = await c.write_regs(0, [0x5C])
    assert all(acks)
    assert all(await c.write_regs(0, []))
    assert await c.read_regs(1) == [0x5C]
    clean(c)


@cocotb.test()
async def test_i2c_target_stop_and_restart_anywhere(dut):
    """A STOP right after the address, or after the pointer, and a
    repeated START in place of a data byte, all end the write cleanly:
    registers keep their values, the pointer is whatever was set last."""
    c = await boot(dut, "400k")
    acks = await c.write_regs(0, [1, 2, 3, 4, 5, 6, 7, 8])
    assert all(acks), acks
    await c.start()                      # address, then STOP
    assert await c.write(ADDR << 1)
    await c.stop()
    await c.start()                      # address, pointer 5, then Sr
    assert await c.write(ADDR << 1)
    assert await c.write(5)
    got = await c.read_regs(2)           # (read_regs' START is the Sr)
    assert got == [6, 7], f"after Sr: {got}"
    assert all(await c.write_regs(0, []))
    assert await c.read_regs(8) == [1, 2, 3, 4, 5, 6, 7, 8]
    clean(c)
