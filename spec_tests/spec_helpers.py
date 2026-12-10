"""Spec-derived helpers for the black-box conformance suite.

Everything here is written from docs/isa.md, docs/architecture.md,
docs/protocol_timing.md, docs/serial_engine.md and docs/threads.md alone. Nothing is taken from the RTL, the
reference model, the assembler or the existing tests.

Three parts:
  * a pure-Python encoder/assembler (no cocotb needed; self-test with
    `python3 spec_helpers.py`)
  * a pure-Python reference model of the serial engine (SerCfg, CRC,
    ser_tx_bits encoder, ser_rx_decode receiver), self-tested against
    published CRC check values and hand-derived waveforms
  * `Chip`, a pin-level driver: clock, reset, the LOAD-mode boot
    handshake, the START pulse, the runtime host handshake, a pad model
    for uio, and an event log of every output change.
"""

try:  # the encoder half must work without cocotb (self-test)
    import cocotb
    from cocotb.clock import Clock
    from cocotb.triggers import FallingEdge
except ImportError:  # pragma: no cover
    cocotb = None

# ---------------------------------------------------------------------------
# Encoding (isa.md "Instruction formats" and "Opcode table")
# ---------------------------------------------------------------------------
# isa.md Opcode table, `value` column.
OP = dict(NOP=0, HALT=1, RET=2, BRANCH=3, LDI=4, SET=5, OUT=6, IN=7,
          SHIFT=8, DELAY=9, WAIT=10, TEST=11, OUTB=12, INB=13, LOAD=14,
          STORE=15, LOOP=16, CMP=17, LOADX=18,
          # isa.md Opcode table rows `19` XOR and `20` ADD, both reg-reg
          # ("Resolved (2026-10-23): XOR and ADD added (opcodes 19 and 20,
          # reg-reg format)").
          XOR=19, ADD=20)
# isa.md Opcode table row `30-31` *reserved* ("21-29 were reserved too until
# the serial engine took 21-24, 2026-11-04, ISA v2 took 25-28 and the
# threads 29, 2026-12").
# (spec-conformance pass 5: was 25-31 before ISA v2; pass 6: was 29-31
# before THREAD took 29.)
RESERVED_OPS = list(range(30, 32))
# isa.md row `29` THREAD, branch format `opcode(5) | addr(9) | cond(2)`;
# threads.md: cond 00 TSTART addr, 01 TSTOP, 10 TID, 11 illegal (NOP +
# illegal-opcode flag).
THREAD_OP = 29
TSTART, TSTOP, TID, TILLEGAL = 0, 1, 2, 3
# isa.md rows 25-28 (ISA v2): RR is reg-reg with a function field in
# word[2:0]; ALUI/ALUI2/CMPI are reg+imm with `sel(1) | imm8(8)`.
V2 = dict(RR=25, ALUI=26, ALUI2=27, CMPI=28)
V2_OPS = list(range(25, 29))
# isa.md Reg-reg format: "0 AND, 1 OR, 2 SUB, 3 MOV, 4 STOREX, 5 JR; 6 and 7
# are illegal".
RR_FN = dict(AND=0, OR=1, SUB=2, MOV=3, STOREX=4, JR=5)
RR_ILLEGAL_FNS = (6, 7)
# (parent edit 2026-11-04: 21-24 became the serial engine's SCFG/STX/SRX/SRD,
# docs/serial_engine.md. Spec tests for them: test_ser_* in
# test_spec_conformance.py, spec-conformance pass 4.)
ENGINE_OPS = list(range(21, 25))
# isa.md Opcode table rows 21-24 and serial_engine.md: "Four opcodes from the
# reserved range drive it: SCFG, STX, SRX, SRD (21-24)".
ENG = dict(SCFG=21, STX=22, SRX=23, SRD=24)
# (parent edit 2026-10-23: was 19-31 until XOR/ADD took 19 and 20; this list
# follows the doc mechanically. Spec tests FOR XOR/ADD are left to an
# independent spec-conformance pass, not written here.)

# isa.md Branch format cond table.
COND_ALWAYS, COND_FLAG_SET, COND_FLAG_CLEAR, COND_CALL = 0, 1, 2, 3

# isa.md SET row: Rd(2) repurposed as sticky drive mode.
KEEP, PP, OD, INPUT = 0, 1, 2, 3

# architecture.md Pin map: pin_index -> uio bit (identity), roles.
PIN_GO, PIN_STATUS, PIN_ERROR = 4, 5, 6
PROTOCOL_PINS = (0, 1, 2, 3, 7)


def _chk(v, bits, name):
    if not isinstance(v, int) or not 0 <= v < (1 << bits):
        raise ValueError(f"{name}={v!r} does not fit in {bits} bits")
    return v


def enc_0op(op, low11=0):
    """0-operand format: opcode = word[15:11]; low 11 bits don't-care."""
    return (_chk(op, 5, "op") << 11) | _chk(low11, 11, "low11")


def enc_branch(op, addr, low2):
    """Branch / LOOP format: opcode(5) | addr(9) | cond-or-Rd(2), MSB-first."""
    return (_chk(op, 5, "op") << 11) | (_chk(addr, 9, "addr") << 2) | _chk(low2, 2, "low2")


def enc_ri(op, rd, imm):
    """Reg+immediate format: opcode(5) | Rd(2) | imm(9)."""
    return (_chk(op, 5, "op") << 11) | (_chk(rd, 2, "rd") << 9) | _chk(imm, 9, "imm")


def enc_rr(op, rd, rs, reserved7=0):
    """Reg-reg format: opcode(5) | Rd(2) | Rs(2) | reserved(7)."""
    return ((_chk(op, 5, "op") << 11) | (_chk(rd, 2, "rd") << 9)
            | (_chk(rs, 2, "rs") << 7) | _chk(reserved7, 7, "reserved7"))


def enc_rrf(rd, rs, fn, page=0, ign=0):
    """isa.md ISA v2 `RR` (25): reg-reg format `opcode(5) | Rd(2) | Rs(2) |
    reserved(7)` with 'a function field in word[2:0]'; 'JR also uses word[3]
    as its page bit. word[6:4], and word[3] for the other functions, are
    ignored.' `ign` is word[6:4]."""
    return ((V2["RR"] << 11) | (_chk(rd, 2, "rd") << 9) | (_chk(rs, 2, "rs") << 7)
            | (_chk(ign, 3, "ign") << 4) | (_chk(page, 1, "page") << 3) | _chk(fn, 3, "fn"))


def enc_ri_sel(op, rd, sel, imm8):
    """isa.md Reg+immediate format: 'ALUI/ALUI2/CMPI (26-28) split imm as
    sel(1) | imm8(8): imm[8] picks one of the opcode's two operations and
    imm[7:0] is the constant, in LDI's position.'"""
    return enc_ri(op, rd, (_chk(sel, 1, "sel") << 8) | _chk(imm8, 8, "imm8"))


def pin_imm(pin, bit, low5=0):
    """isa.md: pin_index(3) = imm[8:6], value/bit_select/level(1) = imm[5],
    (WAIT only) timeout_mantissa(5) = imm[4:0]."""
    return (_chk(pin, 3, "pin") << 6) | (_chk(bit, 1, "bit") << 5) | _chk(low5, 5, "low5")


def delay_cycles(mantissa, exponent):
    """isa.md DELAY/WAIT rows: cycles = mantissa << (exponent*5)."""
    return mantissa << (exponent * 5)


def words_to_bytes(words):
    """isa.md: word[7:0] is the low byte, streamed/fetched first (PC*2),
    word[15:8] second (PC*2+1)."""
    out = []
    for w in words:
        _chk(w, 16, "word")
        out += [w & 0xFF, (w >> 8) & 0xFF]
    return out


class Asm:
    """Tiny two-pass assembler. Branch targets are word indices
    (architecture.md: addr(9) is a word index, fetch does the x2)."""

    def __init__(self):
        self.items = []
        self.labels = {}
        self._n = 0

    # -- plumbing ---------------------------------------------------------
    def here(self):
        return len(self.items)

    def fresh(self):
        self._n += 1
        return f"_L{self._n}"

    def label(self, name):
        if name in self.labels:
            raise ValueError(f"duplicate label {name}")
        self.labels[name] = len(self.items)
        return name

    def _addr(self, t):
        return t if isinstance(t, int) else self.labels[t]

    def raw(self, w):
        self.items.append(_chk(w, 16, "word"))

    def words(self):
        return [x() if callable(x) else x for x in self.items]

    def image(self):
        return words_to_bytes(self.words())

    # -- 0-operand ----------------------------------------------------------
    def nop(self, low11=0):
        self.raw(enc_0op(OP["NOP"], low11))

    def halt(self, low11=0):
        self.raw(enc_0op(OP["HALT"], low11))

    def ret(self, low11=0):
        self.raw(enc_0op(OP["RET"], low11))

    # -- branch ---------------------------------------------------------------
    def branch(self, cond, target):
        self.items.append(lambda: enc_branch(OP["BRANCH"], self._addr(target), cond))

    def jmp(self, t):
        self.branch(COND_ALWAYS, t)

    def beq(self, t):  # isa.md: cond 01 = if flag set
        self.branch(COND_FLAG_SET, t)

    def bne(self, t):  # isa.md: cond 10 = if flag clear
        self.branch(COND_FLAG_CLEAR, t)

    def call(self, t):
        self.branch(COND_CALL, t)

    def loop(self, rd, t):
        self.items.append(lambda: enc_branch(OP["LOOP"], self._addr(t), _chk(rd, 2, "rd")))

    # -- reg+imm ----------------------------------------------------------------
    def ldi(self, rd, value, imm8=0):
        self.raw(enc_ri(OP["LDI"], rd, (_chk(imm8, 1, "imm8") << 8) | _chk(value, 8, "value")))

    def set(self, pin, value, mode=KEEP):
        self.raw(enc_ri(OP["SET"], mode, pin_imm(pin, value)))

    def out(self, rd):
        self.raw(enc_ri(OP["OUT"], rd, 0))

    def in_(self, rd):
        self.raw(enc_ri(OP["IN"], rd, 0))

    def shift(self, rd, right):
        # isa.md SHIFT: imm(0) = direction, 0 = left, 1 = right
        self.raw(enc_ri(OP["SHIFT"], rd, 1 if right else 0))

    def delay(self, mantissa, exponent=0):
        self.raw(enc_ri(OP["DELAY"], exponent, _chk(mantissa, 9, "mantissa")))

    def wait(self, pin, level, mantissa=0, exponent=0):
        self.raw(enc_ri(OP["WAIT"], exponent, pin_imm(pin, level, mantissa)))

    def test(self, rd, bit):
        self.raw(enc_ri(OP["TEST"], rd, _chk(bit, 3, "bit")))

    @staticmethod
    def _bitsel(bit):
        # isa.md OUTB/INB: "bit is 0 or 7"; bit_select(1) = imm[5].
        # isa.md sub-field packing: "For OUTB/INB, bit_select = 0 selects
        # bit 0 and 1 selects bit 7".
        if bit not in (0, 7):
            raise ValueError("OUTB/INB bit must be 0 or 7")
        return 1 if bit == 7 else 0

    def outb(self, rd, pin, bit):
        self.raw(enc_ri(OP["OUTB"], rd, pin_imm(pin, self._bitsel(bit))))

    def inb(self, rd, pin, bit):
        self.raw(enc_ri(OP["INB"], rd, pin_imm(pin, self._bitsel(bit))))

    def load(self, rd, off):
        self.raw(enc_ri(OP["LOAD"], rd, off))

    def store(self, rd, off):
        self.raw(enc_ri(OP["STORE"], rd, off))

    # -- reg-reg ----------------------------------------------------------------
    def cmp(self, rd, rs, reserved7=0):
        self.raw(enc_rr(OP["CMP"], rd, rs, reserved7))

    def loadx(self, rd, rs, reserved7=0):
        self.raw(enc_rr(OP["LOADX"], rd, rs, reserved7))

    def xor(self, rd, rs, reserved7=0):
        # isa.md XOR row: `Rd <= Rd ^ Rs`, reg-reg format.
        self.raw(enc_rr(OP["XOR"], rd, rs, reserved7))

    def add(self, rd, rs, reserved7=0):
        # isa.md ADD row: `Rd <= (Rd + Rs) mod 256`, flag = carry out.
        self.raw(enc_rr(OP["ADD"], rd, rs, reserved7))

    # -- serial engine (isa.md rows 21-24, docs/serial_engine.md) -------------
    def scfg(self, rs, k):
        # isa.md SCFG row: 'write Rd to engine configuration register k =
        # imm[3:0] (0-8), or a command (15) ... Rd is the *source*'.
        self.raw(enc_ri(ENG["SCFG"], rs, _chk(k, 4, "k")))

    def stx(self, rs):
        # isa.md STX row: 'queue Rd for transmission ... imm unused'.
        self.raw(enc_ri(ENG["STX"], rs, 0))

    def srx(self, rd, mant=0, exp=0):
        # isa.md SRX row: 'Timeout = imm[6:0] << (imm[8:7] * 5) cycles'.
        self.raw(enc_ri(ENG["SRX"], rd, (_chk(exp, 2, "exp") << 7) | _chk(mant, 7, "mant")))

    def srd(self, rd, k):
        # isa.md SRD row: 'Rd <= serial engine status (k = imm[3:0] = 0) or
        # CRC bits 7:0 / 15:8 (k = 1 / 2); other k read 0'.
        self.raw(enc_ri(ENG["SRD"], rd, _chk(k, 4, "k")))

    # -- ISA v2 (isa.md rows 25-28) ---------------------------------------------
    def rrf(self, fn, rd, rs, page=0, ign=0):
        self.raw(enc_rrf(rd, rs, fn, page, ign))

    def and_(self, rd, rs, page=0, ign=0):
        self.rrf(RR_FN["AND"], rd, rs, page, ign)

    def or_(self, rd, rs, page=0, ign=0):
        self.rrf(RR_FN["OR"], rd, rs, page, ign)

    def sub(self, rd, rs, page=0, ign=0):
        self.rrf(RR_FN["SUB"], rd, rs, page, ign)

    def mov(self, rd, rs, page=0, ign=0):
        self.rrf(RR_FN["MOV"], rd, rs, page, ign)

    def storex(self, rd, rs, page=0, ign=0):
        # isa.md row 25: 'STOREX writes Rd to data memory at 512 + Rs'
        self.rrf(RR_FN["STOREX"], rd, rs, page, ign)

    def jr(self, rs, page=0, rd=0, ign=0):
        # isa.md row 25: 'JR jumps to word word[3]*256 + Rs'
        self.rrf(RR_FN["JR"], rd, rs, page, ign)

    def andi(self, rd, k):
        self.raw(enc_ri_sel(V2["ALUI"], rd, 0, k))

    def ori(self, rd, k):
        self.raw(enc_ri_sel(V2["ALUI"], rd, 1, k))

    def xori(self, rd, k):
        self.raw(enc_ri_sel(V2["ALUI2"], rd, 0, k))

    def addi(self, rd, k):
        self.raw(enc_ri_sel(V2["ALUI2"], rd, 1, k))

    def cmpi(self, rd, k):
        self.raw(enc_ri_sel(V2["CMPI"], rd, 0, k))

    def cmplti(self, rd, k):
        self.raw(enc_ri_sel(V2["CMPI"], rd, 1, k))

    # -- threads (isa.md row 29, docs/threads.md) ---------------------------------
    def thread(self, cond, addr=0):
        """THREAD with an explicit cond and a (possibly ignored) addr; addr may
        be a label."""
        _chk(cond, 2, "cond")
        self.items.append(lambda: enc_branch(THREAD_OP, self._addr(addr), cond))

    def tstart(self, target):
        # threads.md: 'TSTART addr: the other thread runs from word addr'
        self.thread(TSTART, target)

    def tstop(self, addr=0):
        # threads.md: 'TSTOP: the other thread stops ... addr ignored'
        self.thread(TSTOP, addr)

    def tid(self, addr=0):
        # threads.md: 'TID: flag = the executing thread's number ... addr ignored'
        self.thread(TID, addr)

    def ldi_addr(self, rd, target, hi=False):
        """LDI Rd, (word index of label `target`) & 0xFF (or >> 8 if hi),
        resolved lazily like branch targets."""
        self.items.append(lambda: enc_ri(OP["LDI"], _chk(rd, 2, "rd"),
                                         (self._addr(target) >> 8) if hi
                                         else (self._addr(target) & 0xFF)))

    def org(self, word):
        """Pad with NOP (all-zero words, isa.md NOP row) up to word index
        `word`, so code can be placed in the data region (isa.md Branch
        format: words 256-511 'fetches the data region ... and executes it
        like any other code')."""
        if len(self.items) > word:
            raise ValueError(f"org {word}: already at {len(self.items)}")
        while len(self.items) < word:
            self.items.append(0)


# ---------------------------------------------------------------------------
# Pure reference values for XOR/ADD (isa.md rows 19 and 20)
# ---------------------------------------------------------------------------
def ref_xor(rd, rs):
    """isa.md XOR row: `Rd <= Rd ^ Rs`; flag untouched."""
    return (rd ^ rs) & 0xFF


def ref_add(rd, rs):
    """isa.md ADD row: `Rd <= (Rd + Rs) mod 256`; 'sets the shared flag to
    the carry out (1 iff Rd + Rs > 255)'. Returns (result, flag)."""
    return (rd + rs) & 0xFF, 1 if rd + rs > 255 else 0


# ISA v2 reference values (isa.md rows 25-28). Each returns (Rd', flag')
# with flag' = None meaning 'flag untouched'.
def ref_v2(op, x, y):
    if op == "and":
        return x & y, None
    if op == "or":
        return x | y, None
    if op == "sub":     # 'Rd <= (Rd - Rs) mod 256, flag = borrow (1 iff Rs > Rd, unsigned)'
        return (x - y) & 0xFF, 1 if y > x else 0
    if op == "mov":     # 'Rd <= Rs'
        return y, None
    if op == "andi":
        return x & y, None
    if op == "ori":
        return x | y, None
    if op == "xori":    # 'flag untouched'
        return x ^ y, None
    if op == "addi":    # 'flag = carry out (as ADD)'
        return (x + y) & 0xFF, 1 if x + y > 255 else 0
    if op == "cmpi":    # 'Rd unchanged ... flag = (Rd == imm8)'
        return x, 1 if x == y else 0
    if op == "cmplti":  # 'flag = (Rd < imm8), unsigned'
        return x, 1 if x < y else 0
    raise ValueError(op)


def crc8(data, poly=0x07, init=0x00):
    """Plain MSB-first CRC-8 (no reflection, no final XOR). Independent of
    the ISA; used only as the oracle for the firmware CRC idioms."""
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def crc8_table(poly=0x07):
    return [crc8([i], poly) for i in range(256)]


# ---------------------------------------------------------------------------
# Serial engine reference model (docs/serial_engine.md only)
# ---------------------------------------------------------------------------
class SerCfg:
    """The engine's configuration, field by field as serial_engine.md's
    'Configuration: SCFG Rs, k' table lists it."""
    FIELDS = dict(P=33, S=16, nrzi=0, diff=0, se0=0, idle=0, rx_pin=0, crc_tx=0,
                  crc_inv=0, rx_en=0, K=0, width=1, poly=0, crc_start=0, crc_ones=0)

    def __init__(self, **kw):
        for k, v in self.FIELDS.items():
            setattr(self, k, kw.pop(k, v))
        if kw:
            raise ValueError(f"unknown fields {sorted(kw)}")
        # table: 'P = 2-4095', 'S < P', 'width 1-16', K 4 bits, crc_start 0-15
        assert 2 <= self.P <= 4095 and 0 <= self.S < self.P
        assert 1 <= self.width <= 16 and 0 <= self.K <= 15 and 0 <= self.crc_start <= 15
        assert 0 <= self.poly <= 0xFFFF

    def but(self, **kw):
        d = {k: getattr(self, k) for k in self.FIELDS}
        d.update(kw)
        return SerCfg(**d)

    def flags(self):
        # k = 4: bit 0 nrzi, 1 diff, 2 se0, 3 idle, 4 rx_pin, 5 crc_tx,
        # 6 crc_inv, 7 rx_en
        return (self.nrzi | self.diff << 1 | self.se0 << 2 | self.idle << 3
                | self.rx_pin << 4 | self.crc_tx << 5 | self.crc_inv << 6 | self.rx_en << 7)

    def regs(self):
        """(k, value) for SCFG, k = 0-8. Written 0-3, 5-8, then 4 last (4
        holds rx_en; everything else is in place before receive turns on)."""
        r = {0: self.P & 0xFF, 1: self.P >> 8, 2: self.S & 0xFF, 3: self.S >> 8,
             5: self.K | (self.width - 1) << 4, 6: self.poly & 0xFF, 7: self.poly >> 8,
             8: self.crc_start | self.crc_ones << 4, 4: self.flags()}
        return [(k, r[k]) for k in (0, 1, 2, 3, 5, 6, 7, 8, 4)]


# serial_engine.md 'Settings for USB low-speed (50 MHz clock)' table.
USB_CFG = SerCfg(P=33, S=16, nrzi=1, diff=1, se0=1, rx_en=1, crc_tx=1, crc_inv=1,
                 idle=0, rx_pin=0, K=7, width=16, poly=0x8005, crc_start=2, crc_ones=1)
# 'CAN-style stuffing and CRCs': K = 5 ('CAN 5'), CRC-15 (residual 0). The
# CAN polynomial 0x4599 is the standard CAN 2.0 one (not from the doc).
CAN_CFG = SerCfg(P=20, S=10, nrzi=0, diff=0, se0=0, idle=1, rx_pin=0, crc_tx=1,
                 crc_inv=0, K=5, width=15, poly=0x4599, crc_start=0, crc_ones=0)


def bits_lsb(data):
    """STX: 'Queues Rs for transmission, LSB first'; receive: 'shifted in
    LSB first'."""
    return [(b >> i) & 1 for b in data for i in range(8)]


def bitrev(v, n):
    return int(format(v, f"0{n}b")[::-1], 2)


def crc_feed(crc, bits, width, poly):
    """MSB-first shift register of `width` bits (the CRC is transmitted
    'width bits, most significant first'), one input bit at a time in
    transmission order."""
    mask = (1 << width) - 1
    for b in bits:
        fb = b ^ ((crc >> (width - 1)) & 1)
        crc = (crc << 1) & mask
        if fb:
            crc ^= poly & mask
    return crc


def crc_init(cfg):
    # k = 8 bit 4: 'crc_ones: CRC starts at all ones (else 0)'
    return (1 << cfg.width) - 1 if cfg.crc_ones else 0


def crc_of_data(cfg, data):
    """'The CRC covers the data bits of bytes crc_start onward of the
    packet, in transmission order'."""
    return crc_feed(crc_init(cfg), bits_lsb(data[cfg.crc_start:]), cfg.width, cfg.poly)


def crc_field_bits(cfg, crc):
    """'the CRC, if crc_tx: width bits, most significant first, each
    inverted if crc_inv'."""
    return [((crc >> i) & 1) ^ cfg.crc_inv for i in range(cfg.width - 1, -1, -1)]


def ser_tx_bits(cfg, data):
    """Line-level bit times of one transmitted packet.

    Returns (bits, info). bits: list of (p0, p1) per bit time; p1 is None
    when the engine does not drive pin 1 ('In diff mode it also drives pin 1
    with the opposite level'). Rules used:
      * nrzi: 'data 0 = level change, 1 = no change', starting from the
        idle level. ASSUMPTION (NRZ, nrzi = 0): line level = data bit.
      * stuffing: 'after K bits at the same level, the next bit time is a
        stuff bit at the opposite level'; a stuff bit is a bit at a level,
        so it starts the next run (CAN rule; also USB's).
      * end: '1. a stuff bit, if the last bits leave one due; 2. the CRC ...
        stuffed like data; 3. in se0 mode, 2 bit times of SE0 and 1 of idle'.
        A stuff due after the last CRC bit is sent too (see info
        'crc_tail_stuff': AMBIGUOUS, the list puts the stuff bit before the
        CRC).
    info: stuff (indices of stuff bits), crc (register value), first_level,
    data_tail_stuff, crc_tail_stuff."""
    levels = []
    stuff = []
    st = dict(level=cfg.idle, run=0, last=None)

    def put(lv, is_stuff=False):
        st["run"] = st["run"] + 1 if lv == st["last"] else 1
        st["last"] = lv
        st["level"] = lv
        if is_stuff:
            stuff.append(len(levels))
        levels.append(lv)

    def data_bit(b):
        lv = (st["level"] if b else 1 - st["level"]) if cfg.nrzi else b
        put(lv)
        if cfg.K and st["run"] == cfg.K:
            put(1 - lv, True)
            return True
        return False

    tail = False
    for b in bits_lsb(data):
        tail = data_bit(b)
    info = dict(data_tail_stuff=tail, crc_tail_stuff=False)
    crc = crc_of_data(cfg, data)
    info["crc"] = crc
    if cfg.crc_tx:
        for b in crc_field_bits(cfg, crc):
            t = data_bit(b)
        info["crc_tail_stuff"] = t
    out = [(lv, (1 - lv) if cfg.diff else None) for lv in levels]
    if cfg.se0:
        out += [(0, 0), (0, 0), (cfg.idle, (1 - cfg.idle) if cfg.diff else None)]
    info["stuff"] = stuff
    info["first_level"] = levels[0] if levels else None
    return out, info


def ser_rx_decode(cfg, wave, d=2, s_adj=0):
    """Reference receiver over a per-cycle pad waveform `wave` [(p0, p1)].

    d: synchronizer delay in cycles ('synchronized by the same 2-flop path');
    s_adj perturbs S, to check a test does not depend on exact phases.
    Rules (serial_engine.md 'Receive'):
      * start: 'with rx_en and the engine idle, the receive pin leaves the
        idle level';
      * 'Every edge restarts the bit timer, and the line is sampled S clocks
        after the last edge, then every P clocks while no edge comes';
      * each sample, in order: SE0 (se0 mode: ends the packet), a stuff bit
        (after K equal levels: dropped if a level change, else a stuff error
        that ends the packet), else a data bit (NRZI-decoded if nrzi),
        shifted in LSB first, 8 data bits a byte;
      * CRC over data bits of bytes crc_start onward (CRC field included);
      * after an SE0 end: signalled once 'the receive pin [is] at the idle
        level, not SE0'; after a stuff error: 'in se0 mode the engine waits
        for the packet's SE0 and then the idle level; otherwise for K+1 bit
        times (1 if K = 0) at the idle level without a break' (counted
        here as (K+1)*P consecutive clocks). SE0 'only ends a packet in
        se0 mode'.
    Returns events [('byte', v, cycle) | ('end', reason, cycle)] and the CRC
    register after each packet (list)."""
    S = cfg.S + s_adj
    P = cfg.P
    ev, crcs = [], []
    state = "idle"
    prev_rx = None
    n = len(wave)
    s = {}
    for c in range(n + d):
        p0, p1 = wave[min(max(c - d, 0), n - 1)]
        rx = p1 if cfg.rx_pin else p0
        se0now = cfg.se0 and p0 == 0 and p1 == 0
        edge = prev_rx is not None and rx != prev_rx
        prev_rx = rx
        if state == "idle":
            if cfg.rx_en and rx != cfg.idle:
                state = "rx"
                s = dict(nxt=c + S, last=cfg.idle, run=0, nbits=0, cur=[], crc=crc_init(cfg))
            continue
        if state == "rx":
            if edge:
                s["nxt"] = c + S
            if c != s["nxt"]:
                continue
            s["nxt"] = c + P
            if se0now:
                reason = "se0"
            elif cfg.K and s["run"] == cfg.K:
                if rx != s["last"]:
                    s["last"], s["run"] = rx, 1
                    continue
                reason = "stuff"
            else:
                b = (1 if rx == s["last"] else 0) if cfg.nrzi else rx
                s["run"] = s["run"] + 1 if rx == s["last"] else 1
                s["last"] = rx
                if s["nbits"] >= 8 * cfg.crc_start:
                    s["crc"] = crc_feed(s["crc"], [b], cfg.width, cfg.poly)
                s["nbits"] += 1
                s["cur"].append(b)
                if len(s["cur"]) == 8:
                    ev.append(("byte", sum(x << i for i, x in enumerate(s["cur"])), c))
                    s["cur"] = []
                continue
            state = "wait_idle"
            s["reason"] = reason
            s["seen_se0"] = reason == "se0"
            s["idle_run"] = 0
            crcs.append(s["crc"])
            continue
        if state == "wait_idle":
            if s["reason"] == "stuff" and not cfg.se0:
                s["idle_run"] = s["idle_run"] + 1 if rx == cfg.idle else 0
                if s["idle_run"] >= (cfg.K + 1 if cfg.K else 1) * P:
                    ev.append(("end", s["reason"], c))
                    state = "idle"
                continue
            if se0now:
                s["seen_se0"] = True
            elif s["seen_se0"] and rx == cfg.idle:
                ev.append(("end", s["reason"], c))
                state = "idle"
    return ev, crcs


def ser_rx_summary(ev):
    return [(k, v) for (k, v, _c) in ev]


def bits_to_wave(bits, period, lead=0, tail=0, idle_pins=(0, 1)):
    """Per-cycle pad levels for bit times of `period` clocks (float allowed:
    bit i starts at round(i*period), to model a transmitter at a slightly
    different bit rate)."""
    wave = [idle_pins] * lead
    for i, b in enumerate(bits):
        wave += [b] * (round((i + 1) * period) - round(i * period))
    return wave + [idle_pins] * tail


def rx_wave_robust(cfg, wave, ds=(1, 2, 3, 4), s_adjs=(-2, -1, 0, 1, 2)):
    """Self-check that a receive test's expected result does not hinge on an
    unstated synchronizer depth or a cycle of sample phase. Returns the
    common (summary, crcs)."""
    ref = None
    for d in ds:
        for sa in s_adjs:
            ev, crcs = ser_rx_decode(cfg, wave, d, sa)
            r = (ser_rx_summary(ev), crcs)
            if ref is None:
                ref = r
            assert r == ref, f"receive result depends on d={d}, s_adj={sa}: {r} vs {ref}"
    return ref


def usb_wire_bits(data, cfg=USB_CFG):
    """Line levels as (D+, D-) for a USB packet sent with the doc's USB
    settings (the receive tests drive these on the pins)."""
    bits, info = ser_tx_bits(cfg, data)
    return [(p0, p1) for (p0, p1) in bits], info


# ---------------------------------------------------------------------------
# Firmware macros (architecture.md "Host handshake")
# ---------------------------------------------------------------------------
def fw_send(a, r):
    """Firmware -> host (OUT), host-initiated, exactly as architecture.md
    lists it: WAIT GO,1 / OUT Rd / SET STATUS,1 / WAIT GO,0 / SET STATUS,0."""
    a.wait(PIN_GO, 1)
    a.out(r)
    a.set(PIN_STATUS, 1)
    a.wait(PIN_GO, 0)
    a.set(PIN_STATUS, 0)


def fw_ack(a):
    """Same handshake without the OUT (host reads whatever uo_out holds)."""
    a.wait(PIN_GO, 1)
    a.set(PIN_STATUS, 1)
    a.wait(PIN_GO, 0)
    a.set(PIN_STATUS, 0)


def fw_recv(a, r):
    """Host -> firmware (IN): WAIT GO,1 / IN Rd / SET STATUS,1 / WAIT GO,0 /
    SET STATUS,0."""
    a.wait(PIN_GO, 1)
    a.in_(r)
    a.set(PIN_STATUS, 1)
    a.wait(PIN_GO, 0)
    a.set(PIN_STATUS, 0)


def fw_out_flag(a, scratch, base):
    """OUT (base | flag) using only BEQ (cond 01 = flag set)."""
    t, d = a.fresh(), a.fresh()
    a.beq(t)
    a.ldi(scratch, base)
    a.jmp(d)
    a.label(t)
    a.ldi(scratch, base | 1)
    a.label(d)
    a.out(scratch)


# ---------------------------------------------------------------------------
# Pin-level driver
# ---------------------------------------------------------------------------
class SpecTimeout(AssertionError):
    pass


class Chip:
    """Drives only tb's clk/rst_n/ena/ui_in/uio_in and observes only
    uo_out/uio_out/uio_oe.

    Pad model: architecture.md Pin map, rule (2): "TT's uio_in always
    reflects the physical pad regardless of uio_oe, even on a pin the chip
    itself is driving". tb.v wires uio_in straight from a reg, so this class
    emulates the pad: uio_in[b] = uio_out[b] if uio_oe[b] else ext[b], where
    ext is what the outside world (host, slave, pull-up) puts on the wire.

    All activity happens on the falling clock edge: outputs are sampled,
    logged, then the pad/inputs are updated. Cycle numbers are counts of
    falling edges since the Chip was created.
    """

    def __init__(self, dut):
        self.dut = dut
        self.cycle = 0
        self.ext = 0
        self.s_uo = self.s_oe = self.s_out = "x" * 8
        self.events = []  # (cycle, uo_s, oe_s, out_s) on every change
        self.mark_idx = 0
        self.mark_cycle = 0
        self.mark_state = None
        self.last_echo = None
        self.in_load = False
        self.load_violations = []

    @classmethod
    async def create(cls, dut):
        c = cls(dut)
        cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
        dut.ena.value = 1  # contract: ena is always 1
        dut.ui_in.value = 0
        dut.uio_in.value = 0
        dut.rst_n.value = 0
        return c

    # -- sampling ---------------------------------------------------------------
    @staticmethod
    def _bit(s, b):
        return s[len(s) - 1 - b].lower()

    def _sample(self):
        uo = str(self.dut.uo_out.value)
        oe = str(self.dut.uio_oe.value)
        out = str(self.dut.uio_out.value)
        if (uo, oe, out) != (self.s_uo, self.s_oe, self.s_out):
            self.events.append((self.cycle, uo, oe, out))
        self.s_uo, self.s_oe, self.s_out = uo, oe, out
        if self.in_load:
            # architecture.md LOAD: "uio[3:0] (protocol bus) and uio[6:7]
            # are Hi-Z (oe=0) throughout LOAD"; uio[4] hardwired input;
            # uio[5] HOST_STATUS "permanently 1 ... including LOAD".
            bad = [b for b in (0, 1, 2, 3, 4, 6, 7) if self._bit(oe, b) != "0"]
            if bad or self._bit(oe, 5) != "1":
                self.load_violations.append((self.cycle, oe))

    def oe(self, b):
        return self._bit(self.s_oe, b)

    def out(self, b):
        return self._bit(self.s_out, b)

    @staticmethod
    def _drive_of(oe_s, out_s, b):
        o = Chip._bit(oe_s, b)
        if o == "0":
            return "Z"
        if o == "1":
            v = Chip._bit(out_s, b)
            return v if v in "01" else "X"
        return "X"

    def drive(self, b):
        """'Z' (oe=0), '0'/'1' (driven), or 'X'."""
        return self._drive_of(self.s_oe, self.s_out, b)

    @staticmethod
    def _int(s):
        return int(s, 2) if s and all(c in "01" for c in s) else None

    def uo(self):
        return self._int(self.s_uo)

    def oe_int(self):
        return self._int(self.s_oe)

    def out_int(self):
        return self._int(self.s_out)

    # -- input driving ----------------------------------------------------------
    def _drive_pads(self):
        v = 0
        for b in range(8):
            if self.oe(b) == "1":
                bit = 1 if self.out(b) == "1" else 0
            else:
                bit = (self.ext >> b) & 1
            v |= bit << b
        self.dut.uio_in.value = v

    def set_ext(self, b, v):
        """What the outside world drives on uio[b] (or the pull-up level)."""
        if v:
            self.ext |= 1 << b
        else:
            self.ext &= ~(1 << b)
        self._drive_pads()

    def pad(self, b):
        if self.oe(b) == "1":
            return 1 if self.out(b) == "1" else 0
        return (self.ext >> b) & 1

    def set_ui(self, v):
        self.dut.ui_in.value = v & 0xFF

    async def clk(self, n=1):
        for _ in range(n):
            await FallingEdge(self.dut.clk)
            self.cycle += 1
            self._sample()
            self._drive_pads()

    async def wait_until(self, pred, timeout, what):
        for _ in range(timeout):
            if pred():
                return self.cycle
            await self.clk()
        if pred():
            return self.cycle
        raise SpecTimeout(f"timed out after {timeout} cycles waiting for {what}")

    async def wait_drive(self, b, state, timeout, what=None):
        return await self.wait_until(lambda: self.drive(b) == state, timeout,
                                     what or f"uio[{b}] drive state {state}")

    # -- reset / boot / start ----------------------------------------------------
    async def reset(self, cycles=5):
        self.dut.ena.value = 1
        self.dut.ui_in.value = 0
        self.ext = 0
        self.in_load = False
        self.dut.rst_n.value = 0
        self._drive_pads()
        await self.clk(cycles)
        self.dut.rst_n.value = 1
        await self.clk(1)
        # architecture.md: "Reset -> LOAD"
        self.in_load = True
        await self.clk(1)

    async def load_byte(self, b, settle=2, timeout=200):
        """One write of the LOAD-mode handshake (architecture.md LOAD):
        host drives ui_in, asserts HOST_GO; waits HOST_STATUS=1; reads the
        uo_out echo; lowers HOST_GO; waits HOST_STATUS=0. Returns the echo."""
        self.set_ui(b)
        await self.clk(settle)
        self.set_ext(PIN_GO, 1)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "1", timeout,
                              "HOST_STATUS=1 ack of a boot byte")
        echo = self.uo()
        self.set_ext(PIN_GO, 0)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "0", timeout,
                              "HOST_STATUS=0 after HOST_GO dropped (boot)")
        return echo

    @staticmethod
    def expected_echo(k):
        """Echo after the k-th pulse (1-based). architecture.md: echo is the
        counter's low 8 bits post-increment; counter saturates at 1023."""
        return min(k, 1023) & 0xFF

    async def boot(self, image, check_echo=True):
        for k, b in enumerate(image, start=1):
            echo = await self.load_byte(b)
            exp = self.expected_echo(k)
            if check_echo and echo != exp:
                raise AssertionError(f"boot byte #{k}: uo_out echo {echo!r}, "
                                     f"spec expects {exp:#04x}")
            self.last_echo = echo

    def mark(self):
        self.mark_idx = len(self.events)
        self.mark_cycle = self.cycle
        self.mark_state = (self.cycle, self.s_uo, self.s_oe, self.s_out)

    async def start(self, hold=4):
        """START pulse on uio[6] (architecture.md LOAD). Host requirement:
        HOST_GO low before START."""
        assert not (self.ext >> PIN_GO) & 1, "harness bug: HOST_GO high at START"
        self.mark()
        self.set_ext(PIN_ERROR, 1)
        self.in_load = False
        await self.clk(hold)
        self.set_ext(PIN_ERROR, 0)

    async def run(self, prog, data=None, ui=0, hold=4, ext=None):
        """reset -> boot program (+ optional data region) -> START."""
        img = prog.image() if hasattr(prog, "image") else list(prog)
        if data is not None:
            assert len(img) <= 512
            img = img + [0] * (512 - len(img)) + list(data)
            assert len(img) <= 1024
        await self.reset()
        await self.boot(img)
        self.set_ui(ui)
        if ext:
            for b, v in ext.items():
                self.set_ext(b, v)
        await self.clk(3)
        await self.start(hold)

    # -- histories since mark() ------------------------------------------------------
    def _log(self):
        base = [self.mark_state] if self.mark_state else []
        return base + self.events[self.mark_idx:]

    def pin_segments(self, b):
        segs = []
        for (c, _uo, oe, out) in self._log():
            st = self._drive_of(oe, out, b)
            if not segs or segs[-1][1] != st:
                segs.append((c, st))
        return segs

    def pin_hist(self, b, min_dwell=2):
        """Compressed drive-state history of uio[b] since mark(). States that
        last fewer than min_dwell cycles (other than the current one) are
        dropped, so a functional check is not confused with a one-cycle
        oe/out skew; a dedicated test checks atomicity with min_dwell=1."""
        segs = self.pin_segments(b)
        keep = []
        for i, (c, st) in enumerate(segs):
            end = segs[i + 1][0] if i + 1 < len(segs) else None
            if end is not None and end - c < min_dwell:
                continue
            if not keep or keep[-1] != st:
                keep.append(st)
        return keep

    def pin_edges(self, b):
        """(cycle, new_state) for each change of uio[b] after mark()."""
        segs = self.pin_segments(b)
        return segs[1:]

    def uo_hist(self):
        """Compressed uo_out values since mark(), with the value at mark (the
        boot echo) and then a leading 0 stripped (architecture.md: uo_out
        re-cleared at LOAD->FETCH_LO). Values written by OUT follow."""
        vals = []
        for (_c, uo, _oe, _out) in self._log():
            v = self._int(uo)
            v = "X" if v is None else v
            if not vals or vals[-1] != v:
                vals.append(v)
        if vals:
            vals.pop(0)          # the state at mark(): the last boot echo
        if vals and vals[0] == 0:
            vals.pop(0)          # the LOAD->FETCH_LO clear
        return vals

    def uo_edges(self):
        out = []
        prev = None
        for (c, uo, _oe, _out) in self._log():
            if prev is not None and uo != prev:
                out.append((c, self._int(uo)))
            prev = uo
        return out

    async def wait_uo(self, n, timeout=20000, settle=80):
        await self.wait_until(lambda: len(self.uo_hist()) >= n, timeout,
                              f"{n} distinct uo_out values (have {self.uo_hist()})")
        await self.clk(settle)
        return self.uo_hist()

    # -- runtime host handshake (architecture.md Host handshake) -------------------
    async def host_write(self, b, timeout=20000, scramble_after_ack=True):
        """Host -> firmware: drive ui_in, assert GO, wait STATUS=1, drop GO,
        wait STATUS=0. "the host must hold ui_in stable until it observes
        HOST_STATUS=1" -- so after the ack it is legal to change ui_in."""
        self.set_ui(b)
        await self.clk(2)
        self.set_ext(PIN_GO, 1)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "1", timeout, "IN ack STATUS=1")
        self.set_ext(PIN_GO, 0)
        if scramble_after_ack:
            self.set_ui(b ^ 0xFF)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "0", timeout, "IN STATUS=0")

    async def host_read(self, timeout=20000):
        """Firmware -> host: assert GO, wait STATUS=1, read uo_out, drop GO,
        wait STATUS=0."""
        if self.drive(PIN_STATUS) != "0":
            raise AssertionError("host_read: HOST_STATUS not idle-low before request")
        self.set_ext(PIN_GO, 1)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "1", timeout, "OUT STATUS=1")
        v = self.uo()
        self.set_ext(PIN_GO, 0)
        await self.wait_until(lambda: self.drive(PIN_STATUS) == "0", timeout, "OUT STATUS=0")
        return v

    async def host_read_n(self, n, timeout=20000):
        return [await self.host_read(timeout) for _ in range(n)]


# ---------------------------------------------------------------------------
# Self-test of the pure encoder (hand-derived from the spec's bit layout)
# ---------------------------------------------------------------------------
def _decode(w):
    """Independent field slicer straight from isa.md's stated positions."""
    return dict(op=w >> 11, rd=(w >> 9) & 3, imm=w & 0x1FF, addr=(w >> 2) & 0x1FF,
                low2=w & 3, rs=(w >> 7) & 3, res=w & 0x7F, pin=(w >> 6) & 7,
                bit5=(w >> 5) & 1, mant=w & 0x1F)


def _selftest():
    a = Asm()
    a.nop(); a.halt(); a.ret()
    a.jmp(5); a.beq(5); a.bne(5); a.call(5)
    a.branch(3, 511)
    a.ldi(1, 0xA5)
    a.set(7, 1, PP)
    a.out(3); a.in_(2)
    a.shift(0, True)
    a.delay(162, 1)
    a.wait(4, 1)
    a.wait(7, 1, 31, 3)
    a.test(2, 5)
    a.outb(0, 0, 7)
    a.inb(1, 1, 0)
    a.load(3, 511)
    a.store(0, 256)
    a.loop(1, 2)
    a.cmp(1, 2)
    a.loadx(0, 3)
    a.raw(enc_0op(21)); a.raw(enc_0op(31))
    a.xor(2, 1); a.add(3, 0); a.xor(1, 1, 0x7F); a.add(0, 3, 0x2A)
    expect = [0x0000, 0x0800, 0x1000,
              0x1814, 0x1815, 0x1816, 0x1817, 0x1FFF,
              0x22A5, 0x2BE0, 0x3600, 0x3C00, 0x4001, 0x4AA2,
              0x5120, 0x57FF, 0x5C05, 0x6020, 0x6A40, 0x77FF, 0x7900,
              0x8009, 0x8B00, 0x9180, 0xA800, 0xF800,
              # hand-derived: XOR=10011 ADD=10100, Rd=word[10:9], Rs=word[8:7]
              # 10011 10 01 0000000 / 10100 11 00 0000000 /
              # 10011 01 01 1111111 / 10100 00 11 0101010
              0x9C80, 0xA600, 0x9AFF, 0xA1AA]
    got = a.words()
    assert got == expect, [f"{g:#06x}/{e:#06x}" for g, e in zip(got, expect) if g != e]
    # field-level cross-check against the independent slicer
    d = _decode(enc_ri(OP["WAIT"], 2, pin_imm(6, 0, 17)))
    assert (d["op"], d["rd"], d["pin"], d["bit5"], d["mant"]) == (10, 2, 6, 0, 17)
    d = _decode(enc_branch(OP["LOOP"], 300, 3))
    assert (d["op"], d["addr"], d["low2"]) == (16, 300, 3)
    d = _decode(enc_rr(OP["CMP"], 3, 1, 0x55))
    assert (d["op"], d["rd"], d["rs"], d["res"]) == (17, 3, 1, 0x55)
    assert words_to_bytes([0x22A5, 0x0800]) == [0xA5, 0x22, 0x00, 0x08]
    for (op, rd, rs, res) in ((19, 2, 1, 0), (20, 3, 0, 0), (19, 1, 1, 0x7F), (20, 0, 3, 0x2A)):
        w = enc_rr(op, rd, rs, res)
        d = _decode(w)
        assert (d["op"], d["rd"], d["rs"], d["res"]) == (op, rd, rs, res)
    assert OP["XOR"] == 19 and OP["ADD"] == 20
    assert RESERVED_OPS == [30, 31] and V2_OPS == [25, 26, 27, 28] and THREAD_OP == 29
    assert not set(OP.values()) & set(RESERVED_OPS + ENGINE_OPS + V2_OPS + [THREAD_OP])
    assert len(OP) + len(ENGINE_OPS) + len(V2_OPS) + len(RESERVED_OPS) + 1 == 32
    _selftest_threads()
    _selftest_v2()
    # reference models (isa.md rows: wrap mod 256; carry iff sum > 255)
    assert ref_add(0xFF, 0x01) == (0x00, 1) and ref_add(0x7F, 0x80) == (0xFF, 0)
    assert ref_add(0x80, 0x80) == (0x00, 1) and ref_add(0xFF, 0xFF) == (0xFE, 1)
    assert ref_add(0, 0) == (0, 0) and ref_xor(0xA5, 0x5A) == 0xFF and ref_xor(0x3C, 0x3C) == 0
    # CRC-8/poly 0x07 published check value over "123456789"
    assert crc8(b"123456789") == 0xF4, hex(crc8(b"123456789"))
    t = crc8_table()
    c = 0
    for b in b"123456789":
        c = t[c ^ b]
    assert c == 0xF4 and t[0] == 0 and t[1] == 0x07
    # labels resolve to word indices
    b = Asm(); b.jmp("t"); b.nop(); b.label("t"); b.halt()
    assert b.words()[0] == enc_branch(3, 2, 0)
    # protocol_timing.md DELAY table and isa.md reach numbers
    assert delay_cycles(162, 1) == 5184 and delay_cycles(81, 1) == 2592
    assert delay_cycles(40, 1) == 1280 and delay_cycles(27, 1) == 864
    assert delay_cycles(422, 0) == 422 and delay_cycles(511, 1) == 16352
    assert delay_cycles(31, 3) == 1015808  # isa.md WAIT max reach
    # echo model
    assert [Chip.expected_echo(k) for k in (1, 255, 256, 257, 1022, 1023, 1024, 1030)] == \
        [1, 255, 0, 1, 254, 255, 255, 255]
    # range checks
    for bad in (lambda: Asm().ldi(4, 0), lambda: Asm().delay(512),
                lambda: Asm().outb(0, 0, 3), lambda: Asm().set(8, 0)):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("range check missing")
    _selftest_engine()
    print("spec_helpers self-test: OK")


def _selftest_v2():
    """ISA v2 encodings, hand-derived bit strings from isa.md: opcode =
    word[15:11]; RR: Rd word[10:9], Rs word[8:7], ignored word[6:4], page
    word[3], fn word[2:0]; ALUI/ALUI2/CMPI: Rd word[10:9], sel word[8],
    imm8 word[7:0]."""
    b = lambda *parts: int("".join(parts), 2)  # noqa: E731
    a = Asm()
    a.and_(2, 1); a.or_(0, 3); a.sub(3, 0); a.mov(0, 3, ign=7); a.storex(1, 2)
    a.jr(3, page=1); a.jr(0, page=0, rd=2, ign=5); a.sub(1, 1, page=1)
    a.rrf(6, 0, 1); a.rrf(7, 3, 3, page=1, ign=7)
    a.andi(3, 0x0F); a.ori(1, 0xA5); a.xori(0, 0xFF); a.addi(2, 0x01)
    a.cmpi(1, 0x80); a.cmplti(3, 0x7F)
    exp = [b("11001", "10", "01", "000", "0", "000"),
           b("11001", "00", "11", "000", "0", "001"),
           b("11001", "11", "00", "000", "0", "010"),
           b("11001", "00", "11", "111", "0", "011"),
           b("11001", "01", "10", "000", "0", "100"),
           b("11001", "00", "11", "000", "1", "101"),
           b("11001", "10", "00", "101", "0", "101"),
           b("11001", "01", "01", "000", "1", "010"),
           b("11001", "00", "01", "000", "0", "110"),
           b("11001", "11", "11", "111", "1", "111"),
           b("11010", "11", "0", "00001111"),
           b("11010", "01", "1", "10100101"),
           b("11011", "00", "0", "11111111"),
           b("11011", "10", "1", "00000001"),
           b("11100", "01", "0", "10000000"),
           b("11100", "11", "1", "01111111")]
    got = a.words()
    assert got == exp, [(i, hex(g), hex(e)) for i, (g, e) in enumerate(zip(got, exp)) if g != e]
    assert got[0] == 0xCC80 and got[5] == 0xC98D and got[11] == 0xD3A5 and got[15] == 0xE77F
    for w in got[:10]:
        assert _decode(w)["op"] == 25
    assert [_decode(w)["op"] for w in got[10:]] == [26, 26, 27, 27, 28, 28]
    # lazy label LDI
    c = Asm(); c.ldi_addr(1, "x"); c.org(300); c.label("x"); c.halt()
    assert c.words()[0] == enc_ri(OP["LDI"], 1, 300 & 0xFF)
    c = Asm(); c.ldi_addr(2, "x", hi=True); c.org(300); c.label("x")
    assert c.words()[0] == enc_ri(OP["LDI"], 2, 1)
    # reference values
    assert ref_v2("sub", 0, 1) == (0xFF, 1) and ref_v2("sub", 5, 5) == (0, 0)
    assert ref_v2("sub", 0x7F, 0x80) == (0xFF, 1) and ref_v2("sub", 0x80, 0x7F) == (1, 0)
    assert ref_v2("addi", 0xFF, 1) == (0, 1) and ref_v2("addi", 0x7F, 0x80) == (0xFF, 0)
    assert ref_v2("cmplti", 0x7F, 0x80) == (0x7F, 1) and ref_v2("cmplti", 0x80, 0x7F) == (0x80, 0)
    assert ref_v2("cmplti", 5, 5) == (5, 0) and ref_v2("cmpi", 5, 5) == (5, 1)
    assert ref_v2("mov", 1, 2) == (2, None) and ref_v2("and", 0xF0, 0x3C) == (0x30, None)
    for bad in (lambda: Asm().jr(0, page=2), lambda: Asm().andi(0, 256),
                lambda: Asm().rrf(8, 0, 0), lambda: Asm().mov(0, 0, ign=8)):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("v2 range check missing")


def busy_finish(x0, done, same_cycle):
    """threads.md Scheduling rules 2-6, for a thread whose blocking
    instruction has its first EXECUTE cycle at x0 while the other thread is
    always ready and runs only 3-cycle instructions. `done` is the cycle its
    condition first holds (DELAY/timed-out WAIT: x0 + N, the cycle a
    single-thread core would commit it in). Returns the cycle of its
    finishing EXECUTE.
      * done == x0: 'on its first EXECUTE cycle the instruction is evaluated
        as usual' -> it finishes there, no park.
      * else it parks at x0, the other thread's instructions start at x0+1
        and commit at x0+3+3j; at the first commit boundary where the
        latched condition is visible it resumes the next cycle ('it finishes
        the parked instruction in one EXECUTE cycle').
    same_cycle: AMBIGUOUS whether a condition latched in cycle X is already
    visible at a boundary (commit) in the same cycle X. True: boundary >= X;
    False: boundary > X. The two differ only when X is a commit cycle."""
    if done <= x0:
        return x0
    j = 0
    while True:
        c = x0 + 3 + 3 * j
        if c > done or (same_cycle and c == done):
            return c + 1
        j += 1


def _selftest_threads():
    b = lambda *parts: int("".join(parts), 2)  # noqa: E731
    a = Asm()
    a.tstart(0x155); a.tstop(); a.tid(); a.thread(TILLEGAL, 0x1FF)
    a.tstop(0x1FF); a.tid(0x0AA); a.label("x"); a.tstart("x")
    exp = [b("11101", "101010101", "00"), b("11101", "000000000", "01"),
           b("11101", "000000000", "10"), b("11101", "111111111", "11"),
           b("11101", "111111111", "01"), b("11101", "010101010", "10"),
           b("11101", "000000110", "00")]
    got = a.words()
    assert got == exp, [(i, hex(g), hex(e)) for i, (g, e) in enumerate(zip(got, exp)) if g != e]
    assert got[3] == 0xEFFF and enc_0op(29, 0x7FF) == 0xEFFF
    for w in got:
        d = _decode(w)
        assert d["op"] == 29
    assert _decode(got[0])["addr"] == 0x155 and _decode(got[0])["low2"] == 0
    try:
        Asm().thread(4)
    except ValueError:
        pass
    else:
        raise AssertionError("thread cond range check missing")
    # threads.md example: 'SET high, DELAY 100, SET low is 106 cycles alone,
    # 112-116 cycles with a busy second thread'. SET high commits at e = 0;
    # the other thread's instruction e+1..e+3; DELAY FETCH e+4, e+5, first
    # EXECUTE x0 = e+6; done at x0 + N; finishing EXECUTE F; then one of the
    # other's (F+1..F+3) and SET low (F+4..F+6).
    for n, exp_g in ((0, (12, 12)), (1, (16, 16)), (2, (16, 16)), (3, (16, 19)),
                     (100, (115, 115)), (101, (115, 115)), (102, (115, 118))):
        g = tuple(busy_finish(6, 6 + n, sc) + 6 for sc in (True, False))
        assert g == exp_g, (n, g, exp_g)
        single = 6 + n
        for x in g:  # threads.md: 'between the single-thread time + 3n and + 3n + 4', n = 2
            assert single + 6 <= x <= single + 10, (n, x)
    assert busy_finish(6, 106, True) + 6 in range(112, 117)


def _selftest_engine():
    # -- encodings, hand-derived from isa.md rows 21-24 (reg+imm format) --
    # SCFG R2,5  = 10101 10 000000101 ; STX R3 = 10110 11 000000000
    # SRX R1, m=0x55, e=2 = 10111 01 1_0101_0101 ; SRD R0,2 = 11000 00 000000010
    # SRX R0, m=127, e=3 = 10111 00 111111111 ; SRD R3,15 = 11000 11 000001111
    a = Asm()
    a.scfg(2, 5); a.stx(3); a.srx(1, 0x55, 2); a.srd(0, 2); a.srx(0, 127, 3); a.srd(3, 15)
    assert a.words() == [0xAC05, 0xB600, 0xBB55, 0xC002, 0xB9FF, 0xC60F], \
        [hex(w) for w in a.words()]
    assert sorted(ENG.values()) == ENGINE_OPS
    b = Asm(); b.nop(); b.org(256); b.halt()
    assert len(b.words()) == 257 and b.words()[256] == 0x0800 and len(b.image()) == 514
    # -- config register packing (serial_engine.md table) --
    r = dict(USB_CFG.regs())
    assert r == {0: 33, 1: 0, 2: 16, 3: 0, 4: 0xE7, 5: 0xF7, 6: 0x05, 7: 0x80, 8: 0x12}, r
    assert dict(SerCfg(P=4095, S=500).regs())[1] == 0x0F and dict(SerCfg(P=4095, S=500).regs())[3] == 1
    assert [k for k, _ in USB_CFG.regs()][-1] == 4
    # -- CRC model against published check values over "123456789" --
    m = b"123456789"
    # CRC-16/USB (reflected, init FFFF, xorout FFFF) = 0xB4C8: the doc's
    # MSB-first register, fed LSB-first bytes and sent inverted MSB first,
    # is the reflected CRC sent LSB first.
    assert bitrev(crc_feed(0xFFFF, bits_lsb(m), 16, 0x8005) ^ 0xFFFF, 16) == 0xB4C8
    assert bitrev(crc_feed(0x1F, bits_lsb(m), 5, 0x05) ^ 0x1F, 5) == 0x19     # CRC-5/USB
    msb = [(x >> i) & 1 for x in m for i in range(7, -1, -1)]
    assert crc_feed(0, msb, 15, 0x4599) == 0x059E                              # CRC-15/CAN
    # residuals the doc states: USB CRC16 0x800D, CAN CRC-15 0
    for d in ([0x80, 0xC3], [0x80, 0xC3, 1, 2, 3], [0x80, 0x4B, 0xFF, 0x00, 0xA5]):
        c = crc_of_data(USB_CFG, d)
        assert crc_feed(0xFFFF, bits_lsb(d[2:]) + crc_field_bits(USB_CFG, c), 16, 0x8005) == 0x800D
        c = crc_of_data(CAN_CFG, d)
        assert crc_feed(0, bits_lsb(d) + crc_field_bits(CAN_CFG, c), 15, 0x4599) == 0
    # -- transmit encoder, hand-derived vectors --
    # USB SYNC 0x80 from idle J (D+ low): K J K J K J K K
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0, se0=0), [0x80])
    assert bits == [(1, 0), (0, 1)] * 3 + [(1, 0), (1, 0)]
    # [0x80, 0xFC]: after SYNC (ends K K), 0,0 -> J K, six 1s keep K: K run
    # is 7 levels -> stuff J, then SE0 SE0 J (serial_engine.md end list).
    bits, info = ser_tx_bits(USB_CFG.but(crc_tx=0), [0x80, 0xFC])
    p0 = "".join(str(x) for x, _ in bits[:-3])
    assert p0 == "10101011" + "01111111" + "0", p0
    assert bits[-3:] == [(0, 0), (0, 0), (0, 1)] and info["data_tail_stuff"] and info["stuff"] == [16]
    # CAN-style NRZ K=5, [0xE0, 0x01]: 00000 s1 111 1 s0 0000 s1 000; the
    # stuff bit starts the next run (it is a bit at that level).
    bits, info = ser_tx_bits(SerCfg(P=5, S=2, K=5), [0xE0, 0x01])
    assert "".join(str(x) for x, _ in bits) == "0000011111000001000" and info["stuff"] == [5, 10, 15]
    assert all(p1 is None for _, p1 in bits)
    # CRC field, CRC-tail stuff (AMBIGUOUS case) payload
    _b, info = ser_tx_bits(USB_CFG, [0x80, 0xC3, 0x00, 0xB9])
    assert info["crc_tail_stuff"] and not info["data_tail_stuff"]
    # -- decoder: round trip of the encoder, robust to sync depth / phase --
    cases = [(USB_CFG, [0x80, 0xC3, 0xFF, 0xFF, 0x00, 0x7F, 0xFE, 0x01]),
             (USB_CFG, [0x80, 0x4B, 0x3F, 0xFF, 0xA5]),
             (USB_CFG.but(crc_tx=0), [0x80, 0xFC])]
    for cfg, d in cases:
        bits, info = ser_tx_bits(cfg, d)
        assert not info["crc_tail_stuff"]
        for per in (32.0, 33.0, 33.333, 34.0):
            w = bits_to_wave(bits, per, lead=40, tail=200)
            summ, crcs = rx_wave_robust(cfg, w)
            exp = list(d)
            if cfg.crc_tx:
                f = crc_field_bits(cfg, info["crc"])
                exp += [sum(f[i] << i for i in range(8)), sum(f[8 + i] << i for i in range(8))]
            assert summ == [("byte", x) for x in exp] + [("end", "se0")], (per, summ)
            if cfg.crc_tx:
                assert crcs == [0x800D]
    # stuff error: SYNC, PID, then the line stays K (no stuff bit)
    w, t_rest, t_idle = usb_stuff_error_wave()
    assert rx_wave_robust(USB_CFG, w)[0] == [("byte", 0x80), ("byte", 0xC3), ("end", "stuff")]
    ev, _ = ser_rx_decode(USB_CFG, w)
    assert ev[-1][2] > t_idle      # the end waits for the packet's SE0, then J
    # the J levels inside the rest of the packet would end it under a
    # 'first idle level' rule: check that the waveform really has them
    assert any(w[c] == (0, 1) for c in range(t_rest, t_idle))
    # non-se0 stuff error: end after K+1 idle bit times without a break
    cfg = SerCfg(P=40, S=20, idle=1, K=3, rx_en=1)
    w = ([(1, 1)] * 50 + [(0, 1)] * 40 + [(1, 1)] * 40 + [(0, 1)] * 160 + [(1, 1)] * 120
         + [(0, 1)] * 80 + [(1, 1)] * 120 + [(0, 1)] * 40 + [(1, 1)] * 600)
    ev, _ = ser_rx_decode(cfg, w)
    assert [e[:2] for e in ev] == [("end", "stuff")] and ev[0][2] >= len(w) - 600 + 160, ev
    # bitrev
    assert bitrev(0x01, 8) == 0x80 and bitrev(0b10110, 5) == 0b01101


USB_GARBAGE = [0x00, 0x00, 0x55, 0x33, 0x00, 0x0F, 0x00, 0x00]


def usb_stuff_error_wave(lead=40, tail=300):
    """SYNC + PID 0xC3 (USB settings), then 9 bit times at K (D+ high) --
    seven equal levels with no stuff bit, a stuff error -- then the rest of
    the packet (NRZI data of USB_GARBAGE: J and K levels, J runs up to 4
    bits, no SE0), then SE0 SE0 J. Returns (wave, index where the rest of
    the packet starts, index of the J after the SE0)."""
    bits, _ = ser_tx_bits(USB_CFG.but(crc_tx=0, se0=0), [0x80, 0xC3])
    assert bits[-1] == (1, 0)
    rest, _ = ser_tx_bits(USB_CFG.but(crc_tx=0, se0=0, K=0), USB_GARBAGE)
    # NRZI from K: the encoder starts from idle J, so invert to continue at K
    rest = [(1 - a, 1 - b) for a, b in rest]
    assert (0, 1) in rest and (0, 0) not in rest
    w = bits_to_wave(bits + [(1, 0)] * 9, USB_CFG.P, lead=lead)
    t_rest = len(w)
    w += bits_to_wave(rest + [(0, 0), (0, 0)], USB_CFG.P)
    t_idle = len(w)
    return w + [(0, 1)] * tail, t_rest, t_idle


if __name__ == "__main__":
    _selftest()
