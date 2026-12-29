<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

A programmable protocol emulator: a small, cycle-exact sequencer CPU
that bit-bangs serial protocols from firmware, rather than fixed UART,
SPI or I2C blocks. A new protocol is a new program, not new silicon.

- **Core.** 16-bit instructions, four 8-bit registers, 29 opcodes, one
  flag, a 4-deep return stack. Every instruction takes 3 cycles plus its own wait time, so
  pin timing is exactly predictable from the program. Full ISA:
  [isa.md](isa.md); microarchitecture: [architecture.md](architecture.md).
- **Pin-oriented instructions.** `SET` drives a pin and sets its drive
  mode (push-pull, open-drain or input, sticky per pin). `OUTB`/`INB`
  move one register bit to or from a pin. `WAIT` blocks until a pin
  reaches a level, with an optional timeout. `DELAY` waits an exact
  number of cycles, up to about 16.7 M (`mantissa << 5*exponent`).
- **Arithmetic for checksums.** `XOR` and `ADD` (carry out to the flag)
  make CRCs and additive checksums ordinary firmware, alongside `CMP`,
  `TEST-bit`, `SHIFT` and `LOOP`.
- **Serial engine.** For protocols too fast to bit-bang (USB low-speed:
  33 clocks a bit), a small engine on pins 0/1 does the bit level --
  bit timing with edge resync, NRZI, bit stuffing, a configurable CRC
  (width up to 16), USB's SE0 end of packet -- and moves whole bytes
  (`SCFG`, `STX`, `SRX`, `SRD`). Everything above the bit level stays
  firmware. Spec: [serial_engine.md](serial_engine.md).
- **Memory.** One IHP 1 KB SRAM macro: bytes 0-511 hold the program (256
  instructions), bytes 512-1023 are data (`LOAD`, `STORE`, `LOADX`).
  A program can continue into data bytes it doesn't use: the CPU runs
  code anywhere in the 1 KB.
- **Loading.** The SRAM is empty at power-up. After reset the chip is in
  LOAD mode and the host streams the program in a byte at a time over
  `ui_in`, with a two-wire handshake. A pulse on START begins execution
  at instruction 0. The chip loses its program when powered down or
  deselected, so the host reloads it each time.
- **Host interface.** Running firmware exchanges bytes with the host over
  `ui_in` (host to chip) and `uo_out` (chip to host), with a 4-phase
  handshake on HOST_GO / HOST_STATUS. Firmware raises HOST_ERROR on
  failures such as a timeout.

Programs are written in assembly and built with `firmware/isa/asm.py`.
Example firmware in `firmware/protocols/`, each verified in simulation
against an independent model of the other end:

| Program | What it does |
|---|---|
| `uart.asm` | UART 8N1 transmitter, baud set at assembly time (tested at 9600, 57600 and 115200) |
| `uart_rx.asm` | UART 8N1 receiver with stop-bit check; framing errors raise HOST_ERROR |
| `uart_selftest.asm` | loopback self-test (TX jumpered to RX), for bring-up |
| `spi.asm` | SPI controller, modes 0-3, full duplex, about 1 MHz by default |
| `i2c.asm` | I2C controller, 7-bit addressing, reads and writes, clock stretching, 100 or 400 kHz |
| `spi_target.asm` | SPI target (peripheral), mode 0, up to 1.5 MHz: the chip follows an external clock |
| `i2c_target.asm` | I2C target (peripheral), 100/400 kHz: an 8-register device at address 0x42; clock stretching, repeated START |
| `onewire.asm` | 1-Wire controller (e.g. DS18B20): reset/presence, write and read bytes; a protocol the chip wasn't designed for |
| `nec_ir.asm` | NEC IR remote transmitter, 38 kHz carrier generated in firmware |
| `ps2_host.asm` | PS/2 keyboard/mouse receiver: follows the device's clock, inhibits it while busy |
| `can_tx.asm` | CAN 2.0A transmitter, 50 kbit/s: stuffing, CRC-15, ACK, arbitration, bit-error detection |
| `can_rx.asm` | CAN 2.0A receiver, 50 kbit/s: resyncs to the transmitter's clock, destuffing, CRC and form checks, ACKs good frames |
| `can_rx_engine.asm` | CAN 2.0A receiver at 500 kbit/s on the serial engine: same checks, ACK and host protocol as `can_rx.asm`, ten times faster |
| `swd.asm` | SWD host (ARM debug): line reset, DP/AP reads and writes, e.g. a Cortex-M's IDCODE |
| `jtag.asm` | JTAG host (IEEE 1149.1): TAP reset, IR/DR scans of 1-255 bits, e.g. a scan chain's IDCODEs |
| `usb_kbd.asm` | USB low-speed (1.5 Mbit/s) HID keyboard: plugs into a PC, enumerates and types a line of text; uses the serial engine |
| `lin_responder.asm` | LIN 2.x responder node, 19200 baud: break detection, PID parity, enhanced checksum; subscribes to one ID, publishes another. Written from the LIN spec after the ISA was fixed, in 77 words |
| `i2c_uart_bridge.asm` | two protocols at once on the two hardware threads: an I2C target whose written bytes come out of a 57600-baud UART |
| `modbus_server.asm` | Modbus RTU server at address 0x11, 19200 8N2 over RS-485 (driver enable on pin 0): read/write holding registers, exception codes 01-03, broadcast writes, frames delimited by 1.5/3.5-character silences, CRC-16 in firmware |
| `sd_spi.asm` | SD card reader in SPI mode: start-up (CMD0/8/55/41/58, CRC7 on every command), SDHC and SDSC addressing, 512-byte block reads streamed to the host with the CRC16 checked |
| `hdmi_cec.asm` | HDMI-CEC device (Playback 1, logical address 4) on one open-drain pin: ACKs messages to it, answers OSD name, power status, CEC version and physical address, Feature Abort for the rest; sends as initiator with signal-free time, arbitration and retries |
| `usb_i2c.asm` | USB-to-I2C bridge: enumerates as a USB low-speed HID device (vendor reports, no driver needed); a PC sends I2C write/read commands as HID reports and gets the results back on the interrupt endpoint |
| `ws2812.asm` | WS2812 LED chain driver (up to 85 LEDs): a protocol the chip wasn't designed for, in 20 instructions |

## How to test

All signals are 3.3 V logic. **Set the project clock to 50 MHz**, not
the demo board's 60 MHz: every firmware timing (UART baud divisors,
serial-engine bit periods, `DELAY` counts) is computed for 50 MHz, and
the design closes timing at 50 MHz in all corners (about 54 MHz at the
slow corner). `pe_host.TTDemoBoardIO()` sets 50 MHz itself; another host
must provide it.

The host library `firmware/host/pe_host.py` does all of the following
on the Tiny Tapeout demo board (MicroPython); the steps below are what it
does, for any other host.

**Load a program.**
1. Hold `rst_n` low, then release it. The chip starts in LOAD mode with
   HOST_STATUS (`uio[5]`) low and all protocol pins Hi-Z.
2. For each byte of the image (from `asm.py`), in order:
   1. put the byte on `ui_in`;
   2. raise HOST_GO (`uio[4]`) and wait for HOST_STATUS to go high
      (byte written; `uo_out` echoes the byte count);
   3. lower HOST_GO and wait for HOST_STATUS to go low.
3. With HOST_GO low, pulse START (`uio[6]`) high for a few clock cycles,
   then release it. Execution begins at instruction 0. After START
   falls, `uio[6]` becomes the HOST_ERROR output.

**Talk to the running program.**
- *Host to chip:* put a byte on `ui_in`, raise HOST_GO. Firmware reads it
  and raises HOST_STATUS. Lower HOST_GO; firmware lowers HOST_STATUS.
- *Chip to host:* raise HOST_GO to ask for a byte. Firmware puts it on
  `uo_out` and raises HOST_STATUS. Read `uo_out`, lower HOST_GO;
  firmware lowers HOST_STATUS.

**Quick check without a peripheral.** Load `uart_selftest.asm` with a
jumper from `uio[0]` (TX) to `uio[1]` (RX) and pulse START. Pass:
HOST_STATUS high and `uo_out` = `0xA5`. Fail: HOST_ERROR high and
`uo_out` = the byte that came back.

## External hardware

Protocol pins are `uio[0]`-`uio[3]` and `uio[7]`. Their role is set by
the firmware:

| Protocol | `uio[0]` | `uio[1]` | `uio[2]` | `uio[3]` |
|---|---|---|---|---|
| UART | TX | RX | | |
| SPI (controller or target) | MOSI | MISO | SCLK | CS |
| I2C | SDA | SCL | | |
| WS2812 | DIN | | | |
| 1-Wire | DQ | | | |
| NEC IR | IR LED (via transistor) | | | |
| PS/2 host | DATA | CLK | | |
| CAN | TXD (to transceiver) | RXD (from transceiver) | | |
| SWD | SWDIO | | SWCLK | |
| JTAG | TDI | TMS | TCK | TDO |
| USB low-speed device | D+ | D- | | |

- **I2C needs pull-up resistors** on SDA and SCL (for example 4.7 kΩ to
  3.3 V at 100 kHz, 2.2 kΩ at 400 kHz): the chip drives them open-drain.
- **1-Wire needs a pull-up** on DQ (4.7 kΩ to 3.3 V), for the same reason.
- **IR LED** on `uio[0]` through an NPN transistor or MOSFET and a current
  resistor: a GPIO pin cannot supply LED current.
- **CAN needs a 3.3 V CAN transceiver** (for example SN65HVD230) between
  the chip and the bus, with the bus's 120 Ω terminations.
- **PS/2 devices are 5 V open-collector:** use a bidirectional
  open-drain level shifter (the kind used for I2C) on DATA and CLK, with
  the 5 V pull-ups on the device side.
- UART, SPI and the host pins need no external parts at 3.3 V. Other
  voltage levels need a level shifter on a Pmod.
- **USB low-speed device:** D+ to `uio[0]` and D- to `uio[1]`, each
  through a 27 Ω series resistor, a 1.5 kΩ pull-up from D- to 3.3 V
  (it tells the PC a low-speed device is attached), and the grounds
  joined. Do not connect VBUS (5 V) to the chip. The USB signal levels
  are 3.3 V, which the pins drive directly.
- **WS2812 LEDs powered from 5 V need a level shifter** on DIN (for
  example a 74AHCT125): their input high threshold is 0.7 x VDD = 3.5 V,
  above the chip's 3.3 V output.
- The host can be any microcontroller with 19 GPIOs: 8 to drive `ui_in`,
  8 to read `uo_out`, plus HOST_GO, HOST_STATUS and START/HOST_ERROR.
  The microcontroller on the Tiny Tapeout demo board can drive and read
  all of the design's pins.
