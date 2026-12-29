# Design write-up

This chip is a protocol emulator you program after fabrication. It
contains no UART, SPI or I2C block. Every protocol is a program for a
small sequencer CPU whose instructions are built around pins and exact
timing. A host loads that program into on-chip SRAM. Three pieces of
hardware sit underneath:

- the CPU itself (docs/isa.md, docs/architecture.md);
- a serial engine for bit rates too fast to toggle pins from software
  (docs/serial_engine.md);
- two hardware threads, so two protocols run at once (docs/threads.md).

This page explains why the design looks like this, what it runs, how a
new protocol gets written, and where it stops. Each section links to the
reference documents for the details.

## The bet

Hardening a fixed list of protocols in silicon wins on speed and loses
the moment someone needs a protocol that isn't on the list. That second
case is the competition's main judging criterion: reprogrammability for
protocols nobody planned for. The design therefore puts protocol logic
in firmware wherever firmware is fast enough. It adds hardware only for
work that is the same in every protocol and too fast for software:

- **Pin timing** is in firmware. The CPU is cycle-exact by construction.
  Every instruction takes 3 cycles, and `DELAY N` takes 3+N. A
  protocol's bit timing is therefore a property of its program, which
  you can check on paper (docs/protocol_timing.md).
- **Bit-level framing at high rates** is in a generic engine, not a
  per-protocol block. One engine handles NRZ/NRZI, bit stuffing, a CRC
  with any polynomial up to 16 bits, and end-of-packet detection, all
  set by `SCFG` writes. It runs USB low-speed (1.5 Mbit/s) and CAN at
  500 kbit/s. These are two unrelated protocols, configured by firmware,
  and the engine has no USB or CAN logic.
- **Concurrency** is two hardware threads, not two copies of a
  peripheral. Any two programs can run together: an I2C target and a
  UART logger, a USB keyboard and an LED chain.

Rejected alternatives, and why:

- **An eFPGA fabric.** More flexible in principle, but it would need a
  synthesis toolchain on the user's side and it is far less area
  efficient at this size.
- **More opcodes per protocol.** This was checked against a
  100-scenario firmware audit (docs/isa.md). The opcode set grew only
  when a protocol could not be written without the new opcode, or would
  have been absurdly long.
- **A CRC peripheral per polynomial.** Replaced by the engine's generic
  CRC and by `XOR`, which covers table-driven or bitwise CRCs in
  software.

## The machine

```
            ui_in (host data)          uo_out (host data / boot echo)
                  |                         ^
   +--------------v-------------------------+----------------------+
   |  sequencer CPU, 2 hardware threads                            |
   |    per thread: PC, R0-R3, flag, 4-deep return stack, timer    |
   |    FETCH_LO - FETCH_HI - EXECUTE, 3 cycles an instruction     |
   +------+-------------------+--------------------+---------------+
          | fetch / LOAD /    | SET OUTB INB WAIT  | SCFG STX SRX SRD
          | STORE / STOREX    |                    |
   +------v--------+   +------v--------+    +------v-----------+
   | 1 KB SRAM     |   | pin control   |    | serial engine    |
   | 512 B program |   | 5 protocol    |<-->| NRZI, stuffing,  |
   | 512 B data    |   | pins, sticky  |    | CRC, EOP on      |
   +---------------+   | drive modes   |    | pins 0-1         |
                       +------+--------+    +------------------+
                              v
                     uio[3:0], uio[7] protocol pins;
                     uio[4] HOST_GO, uio[5] HOST_STATUS, uio[6] START / HOST_ERROR
```

The instruction set (docs/isa.md) has 30 opcodes in 16-bit words:

- **Pins.**
  - `SET`: drive a pin and choose its sticky mode (push-pull,
    open-drain or input).
  - `OUTB`/`INB`: move one register bit to or from a pin.
  - `WAIT`: wait for a pin level, with an optional timeout that
    firmware can branch on.
  - `DELAY`: wait an exact number of cycles, up to 16.7 M.
- **Data and arithmetic.**
  - Four 8-bit registers and one flag.
  - `XOR`, `ADD`, `AND`, `OR`, `SUB`, `MOV`, and immediate forms.
  - 512 bytes of data memory with fixed-address and indexed loads and
    stores.
- **Control.** Branches, `LOOP`, a 4-deep `CALL`/`RET` stack, and `JR`
  jump tables.
- **Engine and threads.** Four engine opcodes, and `THREAD` (`TSTART`,
  `TSTOP`, `TID`).

Firmware is loaded through the same pins it later uses to talk to the
host, with a byte handshake. The demo board's microcontroller does this
with `firmware/host/pe_host.py`.

## What it runs

Every program below is verified end to end in simulation against an
independent model of the other end of the wire, written from that
protocol's own specification. These are not loopback tests.

| Protocol | Role | Rate | Notes |
|---|---|---|---|
| UART 8N1 | TX, RX | 9600-115200 | framing errors raise HOST_ERROR |
| SPI | controller, modes 0-3 | ~1 MHz | full duplex |
| SPI | target, mode 0 | up to 1.5 MHz | follows an external clock |
| I2C | controller | 100 / 400 kHz | clock stretching |
| I2C | target at 0x42, 8 registers | 100 / 400 kHz | stretches the clock itself; repeated START, STOP anywhere |
| CAN 2.0A | TX and RX | 50 kbit/s bit-banged; RX also 500 kbit/s on the engine | stuffing, CRC-15, arbitration, ACK, resync |
| USB 1.1 low-speed | HID keyboard device | 1.5 Mbit/s | enumerates with a host and types text |
| SWD | host | -- | reads a Cortex-M's IDCODE |
| JTAG | host | -- | scan-chain IDCODEs, BYPASS, data registers |
| 1-Wire | controller | standard | reset/presence, bytes |
| PS/2 | keyboard receiver | device clock | inhibits the device while busy |
| NEC IR | transmitter | 38 kHz carrier made in firmware | |
| WS2812 | LED chain | 800 kHz | 20 instructions |
| Modbus RTU | server over RS-485 | 19200 | silence framing, CRC-16, exception codes, broadcast |
| SD card | SPI-mode reader | ~390 kHz | start-up sequence, CRC7 commands, block reads with CRC16 check |
| HDMI-CEC | device (Playback 1) | ~417 bit/s, ms timing | ACK, replies, Feature Abort, arbitration, retries |
| USB to I2C | HID device + I2C controller | 1.5 Mbit/s / 100 kHz | a PC drives I2C through the chip, like an MCP2221 |
| LIN 2.x | responder node | 19200 | break, PID parity, enhanced checksum; see below |
| **I2C to UART bridge** | **two threads at once** | 100/400 kHz in, 57600 out | each byte written over I2C appears on the UART while the I2C bus stays live |

Several of these were not planned when the instruction set was fixed:

- WS2812, 1-Wire, NEC IR, PS/2, SWD, JTAG, CAN and USB;
- LIN, Modbus RTU, SD cards and HDMI-CEC, written after ISA v2 and the
  threads were final;
- the I2C and SPI targets, where the chip follows a clock it does not
  control.

They were added later as programs, without hardware changes. The
exception is the serial engine, added for USB, which CAN then reused
unchanged.

**A protocol from scratch, timed.** To test the claim, a LIN responder
node was written from the LIN 2.x specification after the instruction
set was final, with no hardware change. It covers break detection, the
protected identifier's parity, the enhanced checksum, and one subscribed
and one published frame. The program is 77 words. Writing it and
getting it to pass took about five minutes of wall time. It was written
by an AI model, so treat that figure as a measure of how little the
program needs, not as a typing speed. Its test is a LIN commander model
written from the spec, on a wired-AND bus. The first version of that
test missed a too-low break threshold, so a case was added: another
node's frame whose data looks like a header. A responder that mistook a
0x00 byte for a break would accept it; this one ignores it.

## Writing a new protocol

1. Read the protocol's timing. Each instruction takes 3 cycles at
   50 MHz (60 ns), and `DELAY` fills the rest of a bit. Check the
   per-bit budget in instructions; docs/protocol_timing.md has worked
   examples.
2. Write the program in the assembler's syntax (firmware/README.md). It
   has labels, `.equ`, conditional assembly, `.data` tables, and
   warnings when a requested delay is not exactly encodable.
3. If the bit rate is too high to toggle pins from software, configure
   the serial engine instead: bit period, line coding, stuffing rule
   and CRC. Then move bytes with `STX`/`SRX`.
4. Load it with `pe_host.py` and exchange bytes over the host handshake.

The I2C target is a worked example of the reasoning a new protocol
needs. The chip cannot watch two pins in one instruction. So it detects
START and STOP only where they can legally occur, and it stretches the
clock whenever it needs time, which I2C permits. Its header comment
walks through this.

## Verification

docs/verification.md has the summary and docs/VAL.md the full record.
In short:

- directed tests;
- random programs checked against an independent golden model after
  every instruction, now also with two threads;
- functional coverage;
- a spec-only test suite written by an agent that could not see the
  RTL;
- formal properties proven for all time;
- RTL coverage;
- a mutation gate of deliberate bugs;
- a blind census of every machine-generated mutant, with the survivors
  proven equivalent.

`make signoff` runs all of these as one gate, and a nightly CI run
repeats them.

## Limits, stated plainly

- **Clock.** Firmware timing assumes a 50 MHz clock. The demo board
  defaults to 60 MHz, so the host library sets 50 MHz.
- **Two threads share one instruction stream's slots.** When both are
  busy, each instruction takes 6 cycles instead of 3. A parked `DELAY`
  or `WAIT` resumes up to 4 cycles late (docs/threads.md).
  Exact-timing protocols (WS2812, bit-banged CAN with resync) should run
  with the other thread stopped or parked.
- **One serial engine**, on pins 0-1, owned by one thread at a time.
- **No 10BASE-T Ethernet.** Its 20 MHz Manchester coding needs
  half-bits of 2.5 cycles at 50 MHz.
- **No interrupts.** A thread blocks in `WAIT`/`SRX`. Two threads are
  the concurrency mechanism.
- **Program size** is 256 words in the program region. Code may also
  continue into the data region's unused bytes.
