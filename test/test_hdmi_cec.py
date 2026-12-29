# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test of firmware/protocols/hdmi_cec.asm (a Playback device,
logical address 4) against a TV model (logical address 0) written from
HDMI 1.4b Supplement 1 (CEC).

The CEC line is open-drain: low if either side pulls it. The TV sends
messages with the spec's nominal timing and acknowledges what is
addressed to it. It decodes everything the device sends from the line's
edges alone, checking every timing against the spec's tolerance windows:
- start bit: low 3.5-3.9 ms, 4.3-4.7 ms in all;
- data 0 low 1.3-1.7 ms, data 1 low 0.4-0.8 ms, bit period 2.05-2.75 ms;
- a follower's ACK held to 1.3-1.7 ms;
- at least 5 bit periods of free line before a new initiator starts.

Cases:
- polls, to the device and to an absent address;
- each documented request and its reply;
- Feature Abort for an unknown opcode;
- a broadcast, which gets no ACK and no reply;
- a reply the TV refuses once (NACK), which the device must send again;
- arbitration: the TV starts at the same instant as the device. Its
  address 0 wins at the first 1 the device sends, so the TV's frame must
  come out undisturbed and the device must retry afterwards.
"""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

import test as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware" / "isa"))
import asm as assembler  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "firmware" / "protocols" / "hdmi_cec.asm"
CEC = 0
MS = 50_000                  # cycles per millisecond at 50 MHz
TV, DEV = 0x0, 0x4


def ms(c):
    return c / MS


class Line:
    def __init__(self, dut, host_bits):
        self.dut, self.host = dut, host_bits
        self.tv_low = False
        self.tv_sending = False
        self.refuse = 0            # TV as follower: refuse this many messages to it
        self.level = 1
        self.t = 0
        self.edges = []            # (t, new level)

    def dev_low(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        return (oe >> CEC) & 1 and not (out >> CEC) & 1

    async def run(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.t += 1
            lvl = 0 if (self.tv_low or self.dev_low()) else 1
            if lvl != self.level:
                self.edges.append((self.t, lvl))
                self.level = lvl
            self.dut.uio_in.value = (self.host & ~(1 << CEC)) | (lvl << CEC)


async def low_for(line, cycles):
    line.tv_low = True
    await ClockCycles(line.dut.clk, cycles)
    line.tv_low = False


async def tv_send(line, blocks):
    """TV as initiator, nominal timing. Returns the ACK results (True = ACKed)."""
    line.tv_sending = True
    acks = []
    await low_for(line, int(3.7 * MS))
    await ClockCycles(line.dut.clk, int(0.8 * MS))
    for i, b in enumerate(blocks):
        bits = [(b >> k) & 1 for k in range(7, -1, -1)] + [int(i == len(blocks) - 1)]
        for v in bits:
            await low_for(line, int((0.6 if v else 1.5) * MS))
            await ClockCycles(line.dut.clk, int((1.8 if v else 0.9) * MS))
        await low_for(line, int(0.6 * MS))                 # ACK bit: send a 1
        await ClockCycles(line.dut.clk, int(0.45 * MS))
        acks.append(line.level == 0)                        # sampled at 1.05 ms
        await ClockCycles(line.dut.clk, int(1.35 * MS))
    line.tv_sending = False
    return acks


async def tv_follower(line):
    """TV as follower, always on (except while it sends): decodes each
    message from the line and ACKs every block of one addressed to the TV
    by holding the ACK bit low to 1.5 ms -- unless line.refuse > 0, in
    which case that whole message is refused (and refuse counts down)."""
    clk = line.dut.clk
    while True:
        await RisingEdge(clk)
        if line.tv_sending or line.level == 1:
            continue
        # a falling edge (line just went low), not our own
        await ClockCycles(clk, int(3.4 * MS))
        if line.level == 1:
            continue                                        # not a start bit
        while line.level == 0:
            await RisingEdge(clk)
        bitn, cur, header, ack_me, refusing = 0, 0, None, False, False
        while True:
            n = 0
            while line.level == 1:
                await RisingEdge(clk)
                n += 1
                if n > 4 * MS:
                    break
            if n > 4 * MS or line.tv_sending:
                break
            pos = bitn % 10
            if pos == 9 and ack_me and not refusing:
                line.tv_low = True
                await ClockCycles(clk, int(1.5 * MS))
                line.tv_low = False
            else:
                await ClockCycles(clk, int(1.05 * MS))
                bit = line.level
                if pos < 8:
                    cur = (cur << 1) | bit
                elif pos == 8:
                    if header is None:
                        header = cur
                        ack_me = header & 0x0F == TV
                        refusing = ack_me and line.refuse > 0
                        if refusing:
                            line.refuse -= 1
                    eom, cur = bit, 0
            while line.level == 0:
                await RisingEdge(clk)
            bitn += 1
            if pos == 9 and eom:
                break


def decode(edges, start, stop):
    """Messages on the line between cycles start and stop, from edges only.
    Returns [(blocks, acks, t_start)] and checks the spec timings."""
    falls = [(t, i) for i, (t, l) in enumerate(edges) if l == 0 and start <= t < stop]
    out, cur, k, prev_end = [], None, 0, None
    lows = []
    for t, i in falls:
        rise = next((tt for tt, l in edges[i + 1:] if l == 1), None)
        lows.append((t, rise - t if rise else None))
    j = 0
    while j < len(lows):
        t, low = lows[j]
        if low and 3.4 * MS <= low <= 4.0 * MS:              # start bit
            assert 3.5 * MS <= low <= 3.9 * MS, f"start bit low {ms(low):.3f} ms"
            nxt = lows[j + 1][0] if j + 1 < len(lows) else None
            if nxt:
                assert 4.3 * MS <= nxt - t <= 4.7 * MS, f"start bit period {ms(nxt - t):.3f} ms"
            if prev_end is not None:
                assert t - prev_end >= 5 * 2.4 * MS, f"signal free time {ms(t - prev_end):.2f} ms"
            cur = {"bits": [], "t": t}
            out.append(cur)
            j += 1
            continue
        if cur is not None:
            assert low is not None
            bit = 1 if low < 1.05 * MS else 0
            nxt = lows[j + 1][0] if j + 1 < len(lows) else None
            if nxt and len(cur["bits"]) % 10 != 9:            # inside a block: period check
                assert 2.05 * MS <= nxt - t <= 2.75 * MS, f"bit period {ms(nxt - t):.3f} ms"
            if len(cur["bits"]) % 10 != 9:
                ok = (0.4 * MS <= low <= 0.8 * MS) if bit else (1.3 * MS <= low <= 1.7 * MS)
                assert ok, f"data bit low {ms(low):.3f} ms"
            else:
                if bit == 0:
                    assert 1.3 * MS <= low <= 1.7 * MS, f"ACK held {ms(low):.3f} ms"
            cur["bits"].append(bit)
            prev_end = t + low
        j += 1
    res = []
    for m in out:
        b = m["bits"]
        blocks = [sum(b[n * 10 + i] << (7 - i) for i in range(8)) for n in range(len(b) // 10)]
        acks = [b[n * 10 + 9] == 0 for n in range(len(b) // 10)]
        eoms = [b[n * 10 + 8] for n in range(len(b) // 10)]
        # EOM only on the last block -- unless the initiator stopped after a
        # block that was not acknowledged (it then retries the whole message)
        assert eoms[:-1] == [0] * (len(eoms) - 1), f"EOM bits {eoms}"
        assert eoms[-1] == 1 or (blocks[0] & 0x0F != 0xF and not acks[-1]), f"EOM bits {eoms}, acks {acks}"
        res.append((blocks, acks, m["t"]))
    return res


async def boot(dut):
    prog = assembler.assemble_file(ASM)
    assert not prog.warnings, prog.warnings
    img = prog.image()
    img += [0] * (len(img) % 2)
    uio = await T.reset_and_boot(dut, [img[i] | img[i + 1] << 8 for i in range(0, len(img), 2)])
    line = Line(dut, uio)
    cocotb.start_soon(line.run())
    cocotb.start_soon(tv_follower(line))
    await ClockCycles(dut.clk, 20 * MS)
    return line


async def ask(line, blocks, reply_blocks, refuse=0):
    """TV sends `blocks`; returns (acks, the device's messages afterwards)."""
    t0 = line.t
    line.refuse = refuse
    acks = await tv_send(line, blocks)
    await ClockCycles(line.dut.clk, int((20 + (17 + 26 * reply_blocks) * (refuse + 1)) * MS))
    return acks, decode(line.edges, t0 + 1, line.t)[1:]       # [0] is the TV's own message


@cocotb.test()
async def test_hdmi_cec(dut):
    line = await boot(dut)

    acks, rep = await ask(line, [TV << 4 | DEV], 0)
    assert acks == [True] and rep == [], f"poll to the device: acks {acks}, replies {rep}"
    acks, rep = await ask(line, [TV << 4 | 0x5], 0)
    assert acks == [False] and rep == [], "poll to an absent address must not be ACKed"

    cases = [
        ([TV << 4 | DEV, 0x46], [DEV << 4 | TV, 0x47, 0x50, 0x45]),
        ([TV << 4 | DEV, 0x8F], [DEV << 4 | TV, 0x90, 0x00]),
        ([TV << 4 | DEV, 0x9F], [DEV << 4 | TV, 0x9E, 0x05]),
        ([TV << 4 | DEV, 0x83], [DEV << 4 | 0xF, 0x84, 0x10, 0x00, 0x04]),
        ([TV << 4 | DEV, 0x99], [DEV << 4 | TV, 0x00, 0x99, 0x00]),
    ]
    for req, want in cases:
        acks, rep = await ask(line, req, len(want))
        assert acks == [True] * len(req), f"{[hex(x) for x in req]}: device ACKs {acks}"
        assert len(rep) == 1 and rep[0][0] == want, f"{[hex(x) for x in req]}: replies {rep}"
        directed = want[0] & 0x0F != 0xF
        assert rep[0][1] == [directed] * len(want) if directed else rep[0][1] == [False] * len(want), rep

    acks, rep = await ask(line, [TV << 4 | 0xF, 0x36], 0)
    assert acks == [False, False] and rep == [], "a broadcast: no ACK pulled by the device, no reply"

    # The TV refuses the reply once: the device must send it again.
    acks, rep = await ask(line, [TV << 4 | DEV, 0x8F], 3, refuse=1)
    assert [r[0] for r in rep] == [[DEV << 4 | TV], [DEV << 4 | TV, 0x90, 0x00]], f"retry after NACK: {rep}"
    assert rep[0][1] == [False] and rep[1][1] == [True] * 3

    # Arbitration: the TV starts its own message in the same cycle as the
    # device's reply. TV header 0x05 vs device 0x4F: the second bit is 0 for
    # the TV and 1 for the device, so the TV wins there.
    await tv_send(line, [TV << 4 | DEV, 0x83])            # asks for a broadcast reply
    t_req = line.t
    while not line.dev_low():
        await RisingEdge(dut.clk)
    tv_msg = [TV << 4 | 0x5, 0x36]
    await tv_send(line, tv_msg)
    await ClockCycles(dut.clk, 160 * MS)
    msgs = decode(line.edges, t_req, line.t)
    assert msgs[0][0] == tv_msg, f"the TV's frame must win arbitration intact: {msgs}"
    assert [m[0] for m in msgs[1:]] == [[DEV << 4 | 0xF, 0x84, 0x10, 0x00, 0x04]], \
        f"the device must retry once after losing arbitration: {msgs}"
    dut._log.info("CEC: polls, replies, feature abort, broadcast, NACK retry, arbitration loss and retry")
