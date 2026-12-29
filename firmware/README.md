# Firmware

## Host side

`host/pe_host.py` -- the host library: load a program, start it, talk to
it. Runs on the Tiny Tapeout demo board in MicroPython (TT SDK):

```python
import pe_host
h = pe_host.Host(pe_host.TTDemoBoardIO())   # selects the project, 50 MHz clock
h.load_hex("uart.hex")                      # asm.py -o uart.hex; copy to the board
h.send(0x41)                                # byte to the firmware
b = h.recv()                                # byte from the firmware
```

Reload after any reset, power-down or deselect: the program lives in
SRAM. The boot and handshake protocols are written once, as generators
of pin operations; `test/test_host_loader.py` runs the same generators
against the RTL (loading, talking, reloading, a 522-byte image with a
data region, and a timeout instead of a hang when the firmware doesn't
answer), and catches a wrong boot echo (mutation #19) and a dead
HOST_STATUS (#15). Only the thin SDK adapter, `TTDemoBoardIO`, is
untested until a chip exists.

## Programs

Protocol implementations as programs for the custom ISA (`src/cpu/isa_defs.v`),
not fixed hardware blocks. This is the "programmable, not fixed logic" part of
the brief.

- `isa/asm.py` -- assembler: `.asm` -> the byte image the host streams
  into the SRAM through the LOAD-mode boot sequence (docs/architecture.md
  Pipeline). Encoding reuses `test/isa_asm.py`, the encoder every test
  uses. Syntax and CLI in its module docstring; unit tests in
  `test/test_assembler.py`.
- `protocols/uart.asm` -- UART 8N1 transmitter: bytes from the host (IN
  handshake) out on pin 0, baud set by `.equ BAUD_CYCLES` (override with
  `-D`). Verified end to end on the RTL by `test/test_uart.py` at 115200,
  57600 and 9600 baud with an independent UART receiver model.
- `protocols/uart_rx.asm` -- UART 8N1 receiver: frames on pin 1, sampled
  at bit centres, stop bit checked (framing error raises HOST_ERROR),
  each byte handed to the host with the host-initiated OUT handshake. No
  receive buffer: on back-to-back frames the host must take each byte
  within ~0.4 bit. Verified by `test/test_uart.py` (115200, 9600, sender
  baud error +-2%, framing error + resync).
- `protocols/uart_selftest.asm` -- UART loopback self-test: with TX
  jumpered to RX, sends 8 patterns and checks each comes back (data and
  stop bit) on the same bit grid. Pass: HOST_STATUS=1, uo_out=0xA5. Fail:
  HOST_ERROR=1, uo_out = byte received. Doubles as the silicon bring-up
  check. Verified on the board testbench (`test/test_uart_selftest.py`),
  including that a missing jumper and a stuck-high RX are reported as
  failures.
- `protocols/i2c.asm` -- I2C master, 7-bit addressing, read and write,
  host-driven through a lockstep protocol (address/len in, a status byte
  after the address and after each written byte, read data out; master
  ACKs every read byte but the last). SDA = pin 0, SCL = pin 1,
  open-drain. Handles clock stretching (`WAIT SCL,1,timeout`); a stuck
  SCL times out, reports status 3 and raises HOST_ERROR instead of
  hanging. 100 kHz by default, 400 kHz with `-D SCL_LOW=70 -D
  SCL_HIGH=55`. Verified on the board testbench against an independent
  I2C slave model (`test/test_i2c.py`).
- `protocols/spi.asm` -- SPI master, all four modes (`-D MODE=0..3`),
  MSB first, full duplex. MOSI/MISO/SCLK/CS = pins 0-3. Host sends a
  length, then per byte sends one and gets one back; CS stays low for the
  transaction. 1 MHz default; fastest SCLK half period is 12 cycles for
  CPHA 0 (~2.08 MHz), 15 for CPHA 1 (~1.67 MHz). The CPHA variants differ
  in instruction order, selected with the assembler's `.if`. Verified
  against an independent slave model for every mode (`test/test_spi.py`).
- `protocols/ws2812.asm` -- WS2812 / WS2812B LED driver: a frame of GRB
  bytes from the data region (up to 255 bytes, 85 LEDs) sent on pin 0,
  then a 300 us latch; the host can ask for a resend. Not a protocol the
  chip was designed around: a single-wire pulse-width code at 400/800 ns
  high times, written from the existing ISA. Every pulse is inside the
  datasheet's +-150 ns windows, including the byte-boundary bits, and
  cycle-exact to the budget in the file header. Verified by
  `test/test_ws2812.py` against an independent decoder written from the
  datasheet, over a 255-byte frame covering every bit pair.
- `protocols/spi_target.asm` -- SPI target (peripheral), mode 0: the chip
  follows an external controller's clock with `WAIT` on SCLK instead of
  pacing edges itself. MOSI/MISO/SCLK/CS = pins 0-3, MISO Hi-Z while CS is
  high. One register is the shift register, so each transaction replies
  0x96 and then echoes every byte one byte late; the last byte received
  is shown on `uo_out`. Survives clock pauses of any length while CS is
  low. Speed: exact up to a 14-cycle SCLK half period (1.79 MHz) in
  simulation, where the controller is phase-locked to the chip clock;
  rated 1.5 MHz for a real, asynchronous controller (one cycle of
  synchronizer margin per edge). Verified by `test/test_spi_target.py`
  against an independent mode-0 controller model, which also measures
  that limit (exact at 14, fails at 13).
- `protocols/i2c_uart_bridge.asm` -- two protocols at once on the two
  hardware threads (docs/threads.md): thread 1 is the I2C target below,
  rewritten with ISA v2 (`STOREX` replaces its 32-instruction register
  compare chain, `ANDI` its "mod 8"), and also appends each written byte
  to a 16-byte ring in data memory; thread 0 sends the ring out of a
  57600-baud UART on pin 2. Verified by `test/test_i2c_uart_bridge.py`:
  the I2C controller model below checks the target every cycle while an
  independent UART receiver decodes pin 2, at 100 and 400 kHz, with the
  I2C bus kept busy while the UART is still sending; worst UART edge 7%
  of a bit from the ideal grid (limit 10%).
- `protocols/modbus_server.asm` -- Modbus RTU server (slave) at address
  0x11, 19200 baud 8N2 (the spec's no-parity form), TX/RX on pins 2/3 and
  an RS-485 driver enable on pin 0 (high only while replying). Eight
  16-bit holding registers: function 03 (read, quantity 1-8 here, 1-125
  accepted by the range checks) and 06 (write, echoed); exception 01 for
  any other function, 02 for a register out of range, 03 for a bad
  quantity; broadcast (address 0) writes done silently, reads never
  answered. Frames are delimited by silence as RTU defines: 3.5
  characters before a frame, a gap over 1.5 characters inside one drops
  it. CRC-16/MODBUS bit by bit (`AND`/`XOR`/`SHIFT`); a frame is good if
  the CRC over all of it, its CRC included, is 0. Verified by
  `test/test_modbus_server.py` against a client model written from the
  Modbus serial-line spec, with its own CRC: reads, writes, the three
  exception codes, a foreign address, a bad CRC, a frame broken by a
  2-character gap (dropped), a 1-character gap (accepted), broadcast
  write and read, and that the driver is enabled only while replying.
- `protocols/sd_spi.asm` -- SD card reader in SPI mode (pins as
  `spi.asm`): 80 start-up clocks, CMD0, CMD8 (v2 check), CMD55+ACMD41
  until ready, CMD58 (OCR, CCS: SDHC block addressing or SDSC byte
  addressing), then CMD17 single-block reads on request; the 512 bytes
  go to the host and the CRC16 is checked. Every command carries a
  computed CRC7. Its subroutines live in the data region (`.org`).
  Verified by `test/test_sd_spi.py` against a card model written from
  the SD Physical Layer spec (stricter than a real card: it checks every
  command's CRC7), with random response and data-token delays, for both
  SDHC and SDSC, including a corrupted data CRC (reported as status 6).
- `protocols/hdmi_cec.asm` -- HDMI-CEC device, logical address 4
  (Playback Device 1), physical address 1.0.0.0, on one open-drain pin
  (0). Receives any message (start bit by its 3.5-3.9 ms low, bits by
  their low time, sampled at 1.05 ms), ACKs every block of a message
  addressed to it (ACK bit held low to 1.5 ms), leaves broadcasts and
  others' messages alone. Answers Give OSD Name ("PE"), Give Device
  Power Status, Get CEC Version and Give Physical Address (a broadcast
  Report Physical Address); any other opcode addressed to it gets a
  Feature Abort, never for a broadcast or a Feature Abort. Sends as an
  initiator: waits 7 bit periods of free line, checks the line at every
  1 bit it sends and stops if another initiator holds it low (lost
  arbitration), and retries up to 5 times after a loss or a NACK.
  Verified by `test/test_hdmi_cec.py` against a TV model written from
  the CEC spec that decodes the device's frames from line edges alone
  and checks every timing against the spec's windows: polls, every
  reply, Feature Abort, a broadcast, a NACKed reply resent, and an
  arbitration collision (the TV starts in the same cycle and wins; its
  frame comes out intact and the device retries).
- `protocols/usb_i2c.asm` -- USB-to-I2C bridge. Enumerates as a USB 1.1
  low-speed HID device with vendor-defined 8-byte reports (VID:PID
  1209:0002), so any OS's HID driver reaches it. A command is an output
  report sent with SET_REPORT: `[1, addr7, nwrite 0-4, nread 0-6,
  w0..w3]`; after the control transfer the chip runs START, address+W,
  the writes, then a repeated START, address+R and the reads (ACKing all
  but the last), STOP, on SDA/SCL = pins 2/3 (open-drain, 100 kHz, clock
  stretching honoured). The result `[status, n, r0..r5]` (0 ok, 1 address
  NACK, 2 data NACK, 3 bad command) is the next input report on EP 0x81,
  NAKed until ready. Single-threaded on purpose: USB low-speed needs an
  answer within 7.5 bit times, which a second busy thread would double,
  so the I2C transaction runs in the gap after the control transfer
  (under 1.3 ms, inside the declared 10 ms polling interval). The USB
  side is `usb_kbd.asm`'s. Verified by `test/test_usb_i2c.py`: the USB
  host model (every packet's CRC, toggle, bit rate and turnaround
  checked) enumerates it and runs seven commands against an independent
  I2C target model (write, write-then-read with repeated START, a pure
  read, an absent address, a data NACK, a bad command, clock
  stretching).
- `protocols/lin_responder.asm` -- LIN 2.x responder (slave) node,
  19200 baud, TX/RX on pins 2/3 to a LIN transceiver: break detection
  (>= 11 dominant bits), sync, protected identifier, enhanced checksum;
  subscribes to ID 0x10 (2 bytes, kept only if the checksum is right)
  and publishes them on ID 0x11; other IDs are ignored. Written from the
  LIN spec after the ISA was fixed (77 words). Verified by
  `test/test_lin_responder.py` against a commander model on a wired-AND
  bus, with parity and checksum computed from the spec: publish,
  subscribe, a bad checksum dropped, a foreign ID ignored, and a foreign
  frame whose data imitates a header (a 0x00 byte must not count as a
  break).
- `protocols/i2c_target.asm` -- I2C target (peripheral) at 7-bit
  address 0x42, 100 and 400 kHz: an 8-register device. A write's first
  data byte sets the register pointer, further bytes are written from
  there and the pointer moves on (wrapping 7 -> 0); a read returns the
  registers from the pointer on. Repeated START and STOP are recognised
  at any byte boundary, other addresses get no ACK. SDA/SCL = pins 0/1,
  open-drain. The one place two pins must be watched at once -- SCL high
  in a byte's first bit, where a START or STOP may come -- is a polling
  loop that reads SDA before SCL (the other order mistakes the
  controller's SDA change just after SCL falls for a START or STOP; it
  failed at 400 kHz). Everywhere the firmware needs time it stretches
  the clock, as I2C allows, so nothing races the controller: the longest
  stretch is 97 cycles (2 us) at 400 kHz. Written before ISA v2's STOREX, so register
  writes go through a compare chain. Verified by
  `test/test_i2c_target.py` against an independent controller model
  written from UM10204, which honours stretching and checks the target
  every cycle (drives only low, changes SDA only while SCL is low, data
  set-up time): reset contents, write and read-back with a repeated
  START, pointer wrap, other addresses (never ACKed, bus never driven),
  STOP after the address, Sr after the pointer. Without the stretch after
  a byte, 400 kHz writes are NACKed.
- `protocols/onewire.asm` -- 1-Wire controller, standard speed (e.g. a
  DS18B20 temperature sensor): reset with presence detect, write byte,
  read byte, driven by the host in lockstep (command byte 1/2/3 over the
  usual handshake). DQ = pin 0, open-drain, external pull-up. Slot timing
  is Maxim AN126's recommended set; reads sample ~14 us into the slot.
  Not a protocol the chip was designed around. Verified by
  `test/test_onewire.py` against an independent device model that holds
  the spec's worst case (a 0 held only 15 us, presence at both ends of
  its window), reads a ROM code with a valid CRC8, and checks every
  controller pulse and slot against the spec. Late sampling, a long
  write-1 pulse, a short reset and an early presence sample each fail it.
- `protocols/nec_ir.asm` -- NEC infrared remote transmitter: the host
  gives an address and a command, the firmware sends one NEC frame on
  pin 0 on a 38.11 kHz, 33% duty carrier generated in firmware (drive an
  IR LED through a transistor). The complement bytes go through a copy
  of the send routine with the branch flipped (there is no NOT).
  Verified by `test/test_nec_ir.py` against an independent receiver
  model (demodulates the carrier, decodes NEC with typical tolerances,
  checks every carrier period within 38 kHz +-2%): leader 8983/4503 us.
  A frame takes a minute to simulate, so this runs as its own sign-off
  gate (`make -C test slow`), not per mutant.
- `protocols/ps2_host.asm` -- PS/2 host, receive side (keyboard or
  mouse): follows the device's clock, checks start/parity/stop (parity
  counted with LOOP as a decrement, no XOR), and pulls CLK low after each
  frame -- PS/2's inhibit -- until the host has taken the byte, so the
  device buffers instead of the chip. DATA = pin 0, CLK = pin 1,
  open-drain. Verified by `test/test_ps2_host.py` against an independent
  keyboard model that honours the inhibit: back-to-back scan codes, and
  bad parity / bad stop frames dropped with HOST_ERROR. The test found a
  real firmware bug: after releasing CLK the firmware must wait to see it
  high, or its own low (still in the input synchronizer) reads as the
  next start bit.
- `protocols/can_tx.asm` -- CAN 2.0A transmitter, 50 kbit/s: standard
  data frame (11-bit ID, 0-8 data bytes) with bit stuffing, CRC-15, ACK
  check, arbitration and bit-error detection; status back to the host (0
  sent, 1 no ACK, 2 lost arbitration, 3 bit error). TX = pin 0 to a CAN
  transceiver's TXD, RX = pin 1 from its RXD. Needs XOR/ADD (CRC-15 across
  two bytes, counters). Every per-bit branch is padded so each bit is
  exactly 1000 cycles; the work per bit (381 cycles) is why it runs at 50
  rather than 125 kbit/s with a 75% sample point. 252 of the 256 program
  words. Verified by `test/test_can.py` on a wired-AND bus with an
  independent receiver node (destuffing, its own CRC-15, ACK only for a
  good frame), a competing transmitter and an error injector: frames of
  0-8 bytes incl. stuffing-heavy ones, no ACK, lost arbitration, bit
  error, and every chip edge exactly on the bit grid. An unbalanced pad
  (3 cycles), a wrong polynomial, stuffing after 6, and RTL mutants #27/#28
  each fail it.
- `protocols/can_rx.asm` -- CAN 2.0A receiver, 50 kbit/s: receives
  standard data frames, checks stuffing (stuff error), CRC-15 (run over the
  received CRC too: a good frame leaves remainder 0) and frame form
  (delimiters, EOF), ACKs good frames on the bus, and hands each frame to
  the host (status, then ID, DLC, data). Follows the transmitter's clock
  as CAN requires: hard sync on SOF, then resync on every
  recessive-to-dominant edge (`WAIT RX,0` with a timeout after each
  recessive bit). Written before ISA v2's STOREX, so received bytes go through a shift
  FIFO read back with `LOADX`. 253 of the 256 program words. Verified by
  `test/test_can_rx.py` against an independent transmitter node: frames
  of 0-8 bytes, transmitters 1% slow and 1% fast, and CRC, stuff and form
  errors each reported and not ACKed. With resync disabled the nominal
  frames still pass but the +-1% ones fail; a wrong polynomial or a
  missing ACK fail everywhere.
- `protocols/can_rx_engine.asm` -- the same CAN 2.0A receiver at 500
  kbit/s, on the serial engine (100 clocks a bit, resync on every edge,
  destuffing, CRC-15). Same checks, ACK and host protocol as `can_rx.asm`.
  The engine delivers the frame as bytes, LSB first and not aligned to
  the fields, so they are kept raw and decoded after the frame. The hard
  part is the ACK, which falls a few bits after the last whole byte: when
  the byte ending on CRC bit 12 arrives, the engine's CRC register has
  low 13 bits 0 exactly when the CRC so far is right, and holds CRC bits
  13 and 14 in its top two bits; a nibble table tracks the stuffing run,
  so the firmware knows how many stuff bits come before the delimiter
  and times the ACK from that byte's arrival. Just before the delimiter
  the register must read 0 (all 15 CRC bits right). 253 of the 256
  program words. Verified by `test/test_can_rx_engine.py` against the
  `test_can_rx.py` transmitter node at 100 cycles a bit, nominal and
  +-1%: frames chosen for every stuff position around the CRC end, CRC
  errors at five positions, stuff, delimiter, ACK-delimiter and EOF
  errors, and the ACK checked to lie inside its slot. Transmit stays on
  `can_tx.asm`: a CAN header is not a whole number of bytes, and the
  engine cannot see a lost arbitration.
- `protocols/swd.asm` -- SWD (ARM Serial Wire Debug) host: JTAG-to-SWD
  line reset and DP/AP register reads and writes -- enough to read a
  Cortex-M's IDCODE and drive its debug port. SWDIO = pin 0 (turns around
  mid-transfer: push-pull for the request and write data, input for ACK
  and read data), SWCLK = pin 2, ~1.2 MHz. Request and data parity come
  from XOR folds. Verified by `test/test_swd.py` against an independent
  ADIv5 debug-port model (needs the exact switch sequence; checks request
  start/parity/stop/park and write parity; flags contention when the chip
  drives SWDIO during the target's turn): IDCODE 0x2BA01477, CTRL/STAT
  write and read-back, WAIT ack, corrupted read parity flagged, no answer
  without the switch. Request parity left out, write parity inverted, or
  the turnaround before ACK dropped each fail it.
- `protocols/jtag.asm` -- JTAG (IEEE 1149.1) host: TAP reset and IR/DR
  scans of 1-255 bits, each starting and ending in Run-Test/Idle, with
  the last bit shifted on TMS = 1. TDI = pin 0, TMS = pin 1, TCK = pin 2,
  TDO = pin 3, ~1.1 MHz. The bit count is split into bytes with ADD's
  carry (n - 8 >= 0); a short last byte comes back right-aligned. Verified
  by `test/test_jtag.py` against an independent two-device scan chain
  (4-bit and 6-bit IRs, full 16-state TAP controllers, TDO moving only on
  falling edges; checks TMS/TDI never move while TCK is high): both
  IDCODEs in a 64-bit scan, IR capture values, BYPASS giving a chain
  length of 2, a 32-bit USER register written and read back, 1/7/9-bit
  scans. The last bit shifted with TMS = 0, the IR path entered as DR, no
  right-alignment, or TDO sampled after the falling edge each fail it.
- `protocols/usb_kbd.asm` -- USB low-speed (1.5 Mbit/s) HID boot
  keyboard: enumerates on a PC and types "Hello, TT!" and Enter. D+ =
  pin 0, D- = pin 1 (27 Ohm series resistors, 1.5 kOhm pull-up on D-).
  The serial engine (docs/serial_engine.md) does the bit level: 33-clock
  bits, NRZI, stuffing, the CRC16 of data packets, the EOP. The firmware
  does tokens (CRC5 included), control transfers (GET_DESCRIPTOR,
  SET_ADDRESS, SET_CONFIGURATION, others acknowledged; unknown
  descriptors STALLed), data toggles, the interrupt endpoint and bus
  reset, answering within 2.9-3.9 bit times. 314 words: the subroutines
  sit at words 384-511 via `.org`, above the descriptors. VID:PID
  1209:0001 (pid.codes' shared test ID). Verified by
  `test/test_usb_kbd.py` against an independent USB host model
  (enumeration as an OS does it, every device packet decoded from the
  line and checked for PID, CRC16, toggle, a bit rate within 1.5% and a
  2-7.5 bit-time turnaround) and `test/test_ser.py` (the engine against
  `test/usb_ref.py`, written from the USB spec). No CRC on data packets,
  a wrong CRC5 polynomial, stuffing after 6, no response delay, or no
  EP0 toggle each fail them.
- `protocols/stretch/` -- stretch goals: 10Mbit Ethernet.

Order of work: ISA design → assembler → uart.asm (done: TX) → uart_rx.asm (done) →
i2c.asm (done) → spi.asm (done) → stretch goals.
