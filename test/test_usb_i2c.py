# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test of firmware/protocols/usb_i2c.asm: a PC talks USB to
the chip, the chip talks I2C to a device.

USB side: test_usb_kbd.py's host model. It checks every device packet's
CRC, toggles, bit rate and turnaround. It enumerates the bridge, then
sends commands as HID SET_REPORT control transfers and collects results
from interrupt endpoint 0x81, polling no sooner than the declared 10 ms
interval would allow (3 ms here, with keep-alives).

I2C side: an independent target model, a 16-byte EEPROM-like device at
0x50. A write's first byte sets the pointer, further bytes are stored
there; a read returns bytes from the pointer. It decodes the bus cycle by
cycle (START, STOP, address, data, ACK/NACK) and checks that the chip
only ever pulls a line low. It can stretch the clock and NACK a chosen
data byte.
"""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T
import usb_ref as U
from test_usb_kbd import BIT, UsbHost, req

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "usb_i2c.asm"
SDA, SCL = 2, 3
TADDR = 0x50


class I2CTarget:
    def __init__(self, dut, host):
        self.dut, self.host = dut, host
        self.mem = list(range(0x10, 0x20))
        self.ptr = 0
        self.errors = []
        self.stretch = 0          # cycles to hold SCL low after each ACK
        self.nack_data = None     # index of the written data byte to NACK
        self.sda_low = self.scl_low = False
        self.transactions = 0

    def chip(self, pin):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        if (oe >> pin) & 1 and (out >> pin) & 1:
            self.errors.append(f"chip drives pin {pin} high")
        return bool((oe >> pin) & 1 and not (out >> pin) & 1)

    def lines(self):
        sda = 0 if (self.chip(SDA) or self.sda_low) else 1
        scl = 0 if (self.chip(SCL) or self.scl_low) else 1
        return sda, scl

    async def run(self):
        clk = self.dut.clk
        p_sda, p_scl = 1, 1
        state, bits, byte, nbyte, rw, hold = "idle", 0, 0, 0, 0, 0
        while True:
            await RisingEdge(clk)
            if hold:
                hold -= 1
                if hold == 0:
                    self.scl_low = False
            sda, scl = self.lines()
            # bus lines to the chip (and the USB host's bits 0-1 untouched)
            self.host.host = (self.host.host & ~((1 << SDA) | (1 << SCL))) | (sda << SDA) | (scl << SCL)
            if p_scl and scl and p_sda and not sda:          # START
                state, bits, byte, nbyte = "addr", 0, 0, 0
                self.sda_low = False
            elif p_scl and scl and not p_sda and sda:        # STOP
                state = "idle"
                self.sda_low = False
                self.transactions += 1
            elif not p_scl and scl:                          # rising: sample
                if state in ("addr", "write"):
                    byte = (byte << 1) | sda
                    bits += 1
                elif state == "rack":
                    if sda:                                  # NACK: the controller is done
                        state = "idle_wait"
            elif p_scl and not scl:                          # falling: next bit
                if state in ("addr", "write") and bits == 8:
                    ack = True
                    if state == "addr":
                        rw = byte & 1
                        ack = (byte >> 1) == TADDR
                    elif nbyte == 0:
                        self.ptr = byte & 0x0F
                    else:
                        if self.nack_data is not None and nbyte - 1 == self.nack_data:
                            ack = False
                        else:
                            self.mem[self.ptr] = byte
                            self.ptr = (self.ptr + 1) & 0x0F
                    if state == "write":
                        nbyte += 1
                    self.sda_low = ack
                    state = ("ackr" if rw else "ackw") if ack else "idle_wait"
                    if state == "idle_wait":
                        self.sda_low = False
                    bits = 0
                    byte = 0
                elif state == "ackw":                       # after our ACK: next byte in
                    self.sda_low = False
                    state = "write"
                    if self.stretch:
                        self.scl_low, hold = True, self.stretch
                elif state in ("ackr", "rack_done"):        # drive the next read byte
                    self.rbyte, self.rbits = self.mem[self.ptr], 0
                    self.ptr = (self.ptr + 1) & 0x0F
                    state = "read"
                    self.sda_low = not (self.rbyte >> 7) & 1
                    self.rbits = 1
                    if self.stretch:
                        self.scl_low, hold = True, self.stretch
                elif state == "read":
                    if self.rbits == 8:
                        self.sda_low = False
                        state = "rack"
                    else:
                        self.sda_low = not (self.rbyte >> (7 - self.rbits)) & 1
                        self.rbits += 1
                elif state == "rack":
                    state = "rack_done"
                    self.rbyte, self.rbits = self.mem[self.ptr], 0
                    self.ptr = (self.ptr + 1) & 0x0F
                    state = "read"
                    self.sda_low = not (self.rbyte >> 7) & 1
                    self.rbits = 1
            p_sda, p_scl = sda, scl


async def boot(dut):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    uio = await T.reset_and_boot(dut, [img[i] | img[i + 1] << 8 for i in range(0, len(img), 2)])
    host = UsbHost(dut, uio | (1 << SDA) | (1 << SCL))
    tgt = I2CTarget(dut, host)
    cocotb.start_soon(host.run())
    cocotb.start_soon(tgt.run())
    await ClockCycles(dut.clk, 200)
    return host, tgt


async def control_write(host, addr, setup_req, data):
    await host.setup(addr, setup_req)
    await host.send(U.token("OUT", addr, 0))
    await host.gap()
    await host.send(U.data_packet("DATA1", data))
    assert await host.recv() == U.handshake("ACK"), "SET_REPORT data not ACKed"
    await host.gap(4)
    pid, chunk = await host.in_(addr, 0)
    assert (pid, chunk) == ("DATA1", b""), f"status stage {pid} {chunk}"


async def command(host, addr, cmd, want_toggle):
    await control_write(host, addr, req(0x21, 0x09, 0x0200, 0, 8), bytes(cmd))
    for _ in range(3):                      # >= 3 ms of keep-alives before polling
        await host.gap(1500)
        await host.keepalive()
    pid, rpt = await host.in_(addr, 1, tries=50)
    assert pid == want_toggle, f"EP1 {pid}, want {want_toggle}"
    return list(rpt)


@cocotb.test()
async def test_usb_i2c_bridge(dut):
    host, tgt = await boot(dut)
    a = 5
    await host.reset()
    dev = await host.control_read(0, req(0x80, 6, 0x0100, 0, 64))
    assert dev[8:12] == bytes([0x09, 0x12, 0x02, 0x00]), "VID:PID 1209:0002"
    await host.reset()
    await host.control_nodata(0, req(0x00, 5, a))
    cfg = await host.control_read(a, req(0x80, 6, 0x0200, 0, 34))
    assert cfg[9 + 5:9 + 8] == bytes([3, 0, 0]), "HID interface, no subclass/protocol"
    await host.control_nodata(a, req(0x00, 9, 1))
    rep = await host.control_read(a, req(0x81, 6, 0x2200, 0, 27))
    assert rep[:3] == bytes([0x06, 0x00, 0xFF]), "vendor-defined usage page"
    # EP1 has nothing yet
    await host.send(U.token("IN", a, 1))
    assert await host.recv() == U.handshake("NAK")
    await host.gap(40)

    tog = "DATA0"
    def nxt():
        nonlocal tog
        t, tog = tog, ("DATA1" if tog == "DATA0" else "DATA0")
        return t

    # write 2 bytes at pointer 2
    r = await command(host, a, [1, TADDR, 3, 0, 2, 0xAA, 0xBB, 0], nxt())
    assert r[:2] == [0, 0], r
    assert tgt.mem[2:4] == [0xAA, 0xBB]
    # pointer 1, then read 5 (repeated START)
    r = await command(host, a, [1, TADDR, 1, 5, 1, 0, 0, 0], nxt())
    assert r == [0, 5, 0x11, 0xAA, 0xBB, 0x14, 0x15, 0], [hex(x) for x in r]
    # a pure read carries on from the pointer
    r = await command(host, a, [1, TADDR, 0, 2, 0, 0, 0, 0], nxt())
    assert r[:4] == [0, 2, 0x16, 0x17], r
    # absent address
    r = await command(host, a, [1, 0x51, 1, 1, 0, 0, 0, 0], nxt())
    assert r[:2] == [1, 0], r
    # data NACK on the second data byte
    tgt.nack_data = 1
    r = await command(host, a, [1, TADDR, 3, 0, 8, 0x01, 0x02, 0], nxt())
    assert r[:2] == [2, 0], r
    tgt.nack_data = None
    # bad command
    r = await command(host, a, [1, TADDR, 0, 7, 0, 0, 0, 0], nxt())
    assert r[0] == 3, r
    # clock stretching
    tgt.stretch = 400
    r = await command(host, a, [1, TADDR, 1, 3, 0x0C, 0, 0, 0], nxt())
    assert r[:5] == [0, 3, 0x1C, 0x1D, 0x1E], r
    assert not host.errors, host.errors[:5]
    assert not tgt.errors, tgt.errors[:5]
    dut._log.info(f"USB-I2C bridge: 7 commands; USB turnaround {min(host.turns):.2f}-{max(host.turns):.2f} bit times")
