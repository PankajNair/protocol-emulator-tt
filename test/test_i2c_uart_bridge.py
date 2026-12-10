# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Two protocols at once on the two hardware threads (docs/threads.md):
firmware/protocols/i2c_uart_bridge.asm is an I2C target (thread 1) whose
written bytes come out of a UART transmitter (thread 0).

The I2C side is driven by test_i2c_target.py's independent controller
model, which checks the target every cycle (open-drain only, SDA changes
only while SCL is low, data set-up time, bounded stretching). The UART
side is an independent 8N1 receiver on pin 2 that samples each bit at its
centre and records how far every edge strays from the ideal grid. The
controller keeps using the bus -- more writes, reads back -- while the
UART is still sending, so both protocols are live at the same time.
"""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T
from test_i2c_target import Controller

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "i2c_uart_bridge.asm"
TX = 2
BIT = 868        # 57600 baud at 50 MHz
# Worst edge offset from the ideal grid, as a fraction of a bit. A receiver
# sampling at bit centres fails when an edge moves half a bit minus its own
# clock error: with a receiver up to 4% off (9.5 bits to the stop sample,
# 38% of a bit) that leaves 12%. The limit is 10%. The I2C thread's turns
# are what move UART edges here.
MAX_DEV = 0.10


class UartRx:
    """8N1 receiver on pin TX: start edge, then a sample at each bit's centre."""

    def __init__(self, dut):
        self.dut = dut
        self.frames, self.errors, self.max_dev = [], [], 0.0
        self.busy = False

    def level(self):
        if (int(self.dut.uio_oe.value) >> TX) & 1:
            return (int(self.dut.uio_out.value) >> TX) & 1
        return 1

    async def run(self):
        prev = self.level()
        while True:
            await RisingEdge(self.dut.clk)
            cur = self.level()
            if not (prev == 1 and cur == 0):
                prev = cur
                continue
            self.busy = True
            sample_at = {BIT // 2 + k * BIT: k for k in range(10)}
            samples, edges, lvl = {}, [], 0
            for c in range(1, BIT // 2 + 9 * BIT + 1):
                await RisingEdge(self.dut.clk)
                v = self.level()
                if v != lvl:
                    edges.append(c)
                    lvl = v
                if c in sample_at:
                    samples[sample_at[c]] = v
            if samples[0] != 0 or samples[9] != 1:
                self.errors.append(f"frame {len(self.frames)}: framing, samples {samples}")
            self.frames.append(sum(samples[1 + i] << i for i in range(8)))
            for e in edges:
                k = round(e / BIT)
                if 1 <= k <= 9:
                    self.max_dev = max(self.max_dev, abs(e - k * BIT) / BIT)
            self.busy = False
            prev = lvl


async def boot(dut, mode):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    words = [img[i] | (img[i + 1] << 8) for i in range(0, len(img), 2)]
    uio = await T.reset_and_boot(dut, words)
    c = Controller(dut, uio, mode)
    rx = UartRx(dut)
    cocotb.start_soon(c.run())
    cocotb.start_soon(rx.run())
    await ClockCycles(dut.clk, 50)
    return c, rx


async def bridge(dut, mode):
    c, rx = await boot(dut, mode)
    first = [0x48, 0x69, 0x21, 0x0D, 0x0A]
    assert all(await c.write_regs(3, first)), "NACK in the first write"
    # The UART is still sending; keep the I2C bus busy meanwhile.
    assert rx.busy or len(rx.frames) < len(first), "UART should still be sending"
    assert all(await c.write_regs(0, []))
    regs = await c.read_regs(8)
    assert regs == [0xA5, 0x01, 0x00] + first, f"registers {regs}"
    second = [0x55, 0xAA]
    assert all(await c.write_regs(6, second))
    await ClockCycles(dut.clk, 12 * BIT * (len(first) + len(second)))
    assert not c.errors, c.errors[:5]
    assert not rx.errors, rx.errors
    assert rx.frames == first + second, f"UART got {[hex(b) for b in rx.frames]}"
    assert rx.max_dev <= MAX_DEV, f"worst UART edge {rx.max_dev:.2%} of a bit"
    dut._log.info(f"{mode}: {len(rx.frames)} bytes bridged, worst UART edge {rx.max_dev:.2%} of a bit, "
                  f"longest I2C stretch {c.max_stretch} cycles")


@cocotb.test()
async def test_i2c_uart_bridge_100k(dut):
    await bridge(dut, "100k")


@cocotb.test()
async def test_i2c_uart_bridge_400k(dut):
    await bridge(dut, "400k")
