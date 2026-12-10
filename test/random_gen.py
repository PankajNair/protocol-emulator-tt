# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Random program generator for the protocol-emulator sequencer ISA,
for differential testing against golden_model.py (test_random.py).

Scope matches golden_model.py exactly -- every opcode but the serial
engine's four, ISA v2's included (RR's AND/OR/SUB/MOV/STOREX/JR,
ANDI/ORI/XORI/ADDI, CMPI/CMPLTI). WAIT/IN/INB are scoped down from their full ISA range,
matching io_stimulus.py's own scoping (see its header for the full
reasoning):
  - WAIT/INB's `pin_index` is drawn only from the 5 protocol pins
    (0,1,2,3,7) -- 4/5/6 (HOST_GO/HOST_STATUS/HOST_ERROR) have
    role-specific self-loopback/hardwired-oe semantics this flat
    generator doesn't model, already covered by test.py's directed
    tests.
  - WAIT is only ever generated WITH a nonzero timeout (mandatory,
    never unbounded). This is required, not just conservative: an
    unbounded WAIT against a live random bitstream has no
    hardware-guaranteed termination bound, which would break this
    file's own "MAX_CYCLES trip always means a real bug" guarantee
    below. Unbounded WAIT is already covered by test.py's directed
    tests, so this isn't a coverage loss.

Termination is guaranteed BY CONSTRUCTION, not by chance, so a
MAX_CYCLES trip in test_random.py always means a real bug (RTL hang,
golden-model bug, or a bug in this file), never an expected timeout:
  - JMP/BEQ/BNE targets are always strictly forward (never create a
    cycle).
  - LOOP is only ever emitted as the fixed pattern LDI Rk,C (C=1-8) +
    a small leaf-only body + LOOP body_start,Rk -- guarantees exactly
    C iterations, never open-ended.
  - JR is only ever emitted as LDI Rk,target + JR Rk with a strictly
    forward target in words 0-255, the same rule as JMP.
  - CALL always targets sub_1, the first of a chain of 1-4 subroutines
    appended after the main body: sub_k may CALL sub_k+1 once, and
    each ends in RET. Nesting is therefore at most 4 deep -- the
    return stack's depth (docs/isa.md Branch format) -- so every RET
    returns where it should. A fifth nested CALL drops the oldest
    return address and can loop forever, so it is covered by test.py's
    directed tests instead.
  - Program always ends with a literal HALT.
  - Coverage-closure bursts (test/seq/cov_closure_*.py, CLOSURE_BURSTS)
    are emitted only as whole top-level blocks. Each carries its own
    LDI-seeded (1-8) LOOP whose counter its body never writes, and
    only forward branches to its own labels -- the same rules as
    above, just authored per construct. Two today: a bit-bang TX loop
    (SET pp/od then OUTB/DELAY/SHIFT/LOOP) and a short-timeout WAIT
    retry loop (exercises the met-on-expiry tie rule).

Deliberately NOT supported in v1 (kept flat/non-nested to avoid a
combinatorial explosion of interaction cases): branches, LOOP, and
CALL never appear nested inside a LOOP body or inside the shared
subroutine -- both are leaf-instruction-only. A future version could
relax this once the flat case is proven.

Every seed uses its own random.Random(seed) instance, never the global
random module -- generate_program(seed) is byte-identical every call,
so a failing seed is trivially reproducible standalone:
    python3 test/random_gen.py --seed 137
"""

from __future__ import annotations

import random

import isa_asm as asm
from seq.cov_closure_outb_drive import gen_cov_closure_outb_drive_burst
from seq.cov_closure_wait_tie import gen_cov_closure_wait_tie_burst

DEFAULT_MIN_BLOCKS = 40
DEFAULT_MAX_BLOCKS = 100
DEFAULT_MAX_LOOP_SITES = 4
DEFAULT_MAX_CALL_SITES = 3
DEFAULT_BRANCH_PROB = 0.12
DEFAULT_LOOP_PROB = 0.04
DEFAULT_CALL_PROB = 0.03
# Coverage-closure bursts (test/seq/, written by the coverage-closure
# agent under test/seq/AGENT_CONTRACT.md): whole-construct blocks at top
# level only, each self-contained and termination-safe on its own.
DEFAULT_CLOSURE_PROB = 0.06
DEFAULT_MAX_CLOSURE_SITES = 3
CLOSURE_BURSTS = (gen_cov_closure_outb_drive_burst, gen_cov_closure_wait_tie_burst)
# exponent=0/1 only by default -- keeps a default regression's DELAY
# cost bounded (max 63 and 15*32=480 extra cycles respectively) rather
# than occasionally drawing near the ISA's real ~16.7M-cycle ceiling.
# Override for an occasional heavier run.
DEFAULT_MAX_DELAY_MANTISSA = {0: 63, 1: 15}
# WAIT's mantissa field is only 5 bits (max literal 31, docs/isa.md WAIT
# row) -- exponent=0/1 by default, same "keep a default run's cost
# bounded" reasoning as DELAY above. Mantissa is drawn from [1, cap],
# never 0 -- mandatory nonzero timeout, see module header.
DEFAULT_MAX_WAIT_MANTISSA = {0: 31, 1: 15}

PROGRAM_WORD_LIMIT = 256  # docs/isa.md "Data memory" -- program region is bytes 0-511 = 256 words

# The 5 protocol pins (docs/architecture.md Pin map) -- WAIT/INB's
# random pin_index is drawn only from these, see module header.
PROTOCOL_PIN_INDICES = (0, 1, 2, 3, 7)

_LEAF_OP_POOL = (
    ["LDI"] * 3 + ["OUT"] * 2
    + ["SET", "OUTB", "SHIFT", "DELAY", "TESTBIT", "CMP", "LOAD", "STORE", "LOADX", "NOP",
       "WAIT", "IN", "INB", "XOR", "ADD",
       "AND", "OR", "SUB", "MOV", "STOREX", "ANDI", "ORI", "XORI", "ADDI", "CMPI", "CMPLTI"]
)

_BLOCK_LEAF = "leaf"
_BLOCK_BRANCH = "branch"
_BLOCK_LOOP = "loop"
_BLOCK_CALL = "call"
_BLOCK_JR = "jr"
_BLOCK_CLOSURE = "closure"


def _reg(rng: random.Random, forbid_write: int | None) -> int:
    """A register index 0-3, excluding `forbid_write` when given (used
    for a loop body's register-WRITING opcodes only, see
    _gen_leaf_word's forbid_write_reg parameter)."""
    if forbid_write is None:
        return rng.randint(0, 3)
    choices = [r for r in range(4) if r != forbid_write]
    return rng.choice(choices)


def _gen_leaf_word(
    rng: random.Random,
    max_delay_mantissa: dict,
    max_wait_mantissa: dict | None = None,
    forbid_write_reg: int | None = None,
) -> int:
    """`forbid_write_reg`, when given, excludes that register from every
    register-WRITING opcode's destination (LDI/SHIFT/LOAD/LOADX/IN/INB/XOR/ADD,
    and v2's AND/OR/SUB/MOV/ANDI/ORI/XORI/ADDI)
    -- used only when generating a LOOP body, to protect the loop's own
    counter register from being clobbered mid-loop. Found the hard way:
    an earlier version had no such protection, and SHIFT (or LDI/LOAD/
    LOADX) landing on the loop's counter register inside its own body
    silently undid LOOP's decrement every pass, making the "exactly C
    iterations, guaranteed by construction" claim false -- confirmed via
    a real hang (seed 4, R3 as both loop counter and a body SHIFT's
    destination) before this fix. IN/INB write a GPR too (INB only a
    single bit, but a stray bit flip into the counter register is the
    same hazard class) -- excluded the same way. Read-only uses (CMP,
    STORE reading a register, TESTBIT, OUTB, the loop-index register
    itself via LOOP) are unaffected -- only opcodes that WRITE a GPR
    need excluding."""
    max_wait_mantissa = max_wait_mantissa or DEFAULT_MAX_WAIT_MANTISSA
    op = rng.choice(_LEAF_OP_POOL)
    if op == "LDI":
        return asm.ldi(_reg(rng, forbid_write_reg), rng.randint(0, 255))
    if op == "OUT":
        return asm.out(rng.randint(0, 3))
    if op == "SET":
        mode = rng.choices(
            [asm.SET_MODE_LEAVE, asm.SET_MODE_PUSH_PULL, asm.SET_MODE_OPEN_DRAIN, asm.SET_MODE_INPUT],
            weights=[1, 3, 3, 3],
        )[0]
        return asm.set_pin(mode, rng.randint(0, 7), rng.randint(0, 1))
    if op == "OUTB":
        return asm.outb(rng.randint(0, 3), rng.randint(0, 7), rng.choice([asm.BITSEL_BIT0, asm.BITSEL_BIT7]))
    if op == "SHIFT":
        return asm.shift(_reg(rng, forbid_write_reg), rng.choice([asm.SHIFT_LEFT, asm.SHIFT_RIGHT]))
    if op == "DELAY":
        exponent = rng.choice(sorted(max_delay_mantissa.keys()))
        return asm.delay(rng.randint(0, max_delay_mantissa[exponent]), exponent)
    if op == "TESTBIT":
        return asm.testbit(rng.randint(0, 3), rng.randint(0, 7))
    if op == "CMP":
        return asm.cmp_(rng.randint(0, 3), rng.randint(0, 3))
    if op == "LOAD":
        return asm.load(_reg(rng, forbid_write_reg), rng.randint(0, 511))
    if op == "STORE":
        return asm.store(rng.randint(0, 3), rng.randint(0, 511))
    if op == "LOADX":
        return asm.loadx(_reg(rng, forbid_write_reg), rng.randint(0, 3))
    if op == "XOR":
        return asm.xor_(_reg(rng, forbid_write_reg), rng.randint(0, 3))
    if op == "ADD":
        return asm.add(_reg(rng, forbid_write_reg), rng.randint(0, 3))
    if op in ("AND", "OR", "SUB", "MOV"):
        enc = {"AND": asm.and_, "OR": asm.or_, "SUB": asm.sub, "MOV": asm.mov}[op]
        return enc(_reg(rng, forbid_write_reg), rng.randint(0, 3))
    if op == "STOREX":
        return asm.storex(rng.randint(0, 3), rng.randint(0, 3))
    if op in ("ANDI", "ORI", "XORI", "ADDI"):
        enc = {"ANDI": asm.andi, "ORI": asm.ori, "XORI": asm.xori, "ADDI": asm.addi}[op]
        return enc(_reg(rng, forbid_write_reg), rng.randint(0, 255))
    if op in ("CMPI", "CMPLTI"):
        # Half the constants are values registers commonly hold (reset 0,
        # an increment's 1, the sign and all-ones boundaries), so the
        # equal and boundary outcomes are reached, not just 1 in 256.
        k = rng.choice((0, 1, 0x80, 0xFF)) if rng.random() < 0.5 else rng.randint(0, 255)
        return (asm.cmpi if op == "CMPI" else asm.cmplti)(rng.randint(0, 3), k)
    if op == "NOP":
        return asm.nop()
    if op == "WAIT":
        exponent = rng.choice(sorted(max_wait_mantissa.keys()))
        mantissa = rng.randint(1, max_wait_mantissa[exponent])  # mandatory nonzero, see module header
        return asm.wait_(rng.choice(PROTOCOL_PIN_INDICES), rng.randint(0, 1), mantissa=mantissa, exponent=exponent)
    if op == "IN":
        return asm.in_(_reg(rng, forbid_write_reg))
    if op == "INB":
        return asm.inb(_reg(rng, forbid_write_reg), rng.choice(PROTOCOL_PIN_INDICES),
                        rng.choice([asm.BITSEL_BIT0, asm.BITSEL_BIT7]))
    raise AssertionError(f"unhandled leaf op {op!r}")


def generate_program(
    seed: int,
    min_blocks: int = DEFAULT_MIN_BLOCKS,
    max_blocks: int = DEFAULT_MAX_BLOCKS,
    max_loop_sites: int = DEFAULT_MAX_LOOP_SITES,
    max_call_sites: int = DEFAULT_MAX_CALL_SITES,
    branch_prob: float = DEFAULT_BRANCH_PROB,
    loop_prob: float = DEFAULT_LOOP_PROB,
    call_prob: float = DEFAULT_CALL_PROB,
    max_delay_mantissa: dict | None = None,
    max_wait_mantissa: dict | None = None,
    origin: int = 0,
    extra_blocks=None,
) -> list[int]:
    """Returns a list of 16-bit instruction words. Deterministic in
    `seed` alone (own random.Random instance, no global state).
    `origin` places the program at that word address (a second
    thread's code, test/random_threads.py); `extra_blocks(rng)`, if
    given, may return a leaf-position word to use instead of a random
    leaf (THREAD instructions there)."""
    rng = random.Random(seed)
    max_delay_mantissa = max_delay_mantissa or DEFAULT_MAX_DELAY_MANTISSA
    max_wait_mantissa = max_wait_mantissa or DEFAULT_MAX_WAIT_MANTISSA
    n_blocks = rng.randint(min_blocks, max_blocks)

    # Pass 1: decide the abstract block-type sequence and every forward
    # branch's target BLOCK index, without emitting any real
    # instructions yet -- see module docstring for why this two-pass
    # split is what makes forward-reference scheduling simple instead
    # of needing incremental gap-collision bookkeeping.
    block_types = []
    branch_targets = {}  # block_index -> target_block_index (always > block_index)
    loop_sites = 0
    call_sites = 0
    closure_sites = 0

    for i in range(n_blocks):
        r = rng.random()
        if r < branch_prob:
            gap = rng.randint(1, 15)
            target = min(i + gap, n_blocks - 1)
            if target <= i:
                target = min(i + 1, n_blocks - 1)
            cond = rng.choice([asm.COND_JMP, asm.COND_BEQ, asm.COND_BNE, "JR"])
            if cond == "JR":
                block_types.append({"kind": _BLOCK_JR, "reg": rng.randint(0, 3)})
            else:
                block_types.append({"kind": _BLOCK_BRANCH, "cond": cond})
            if target > i:
                branch_targets[i] = target
            else:
                block_types[-1] = {"kind": _BLOCK_LEAF}  # n_blocks==1 edge case, no room to branch forward
        elif loop_sites < max_loop_sites and r < branch_prob + loop_prob:
            block_types.append({
                "kind": _BLOCK_LOOP,
                "count": rng.randint(1, 8),
                "body_len": rng.randint(2, 6),
                "reg": rng.randint(0, 3),
            })
            loop_sites += 1
        elif call_sites < max_call_sites and r < branch_prob + loop_prob + call_prob:
            block_types.append({"kind": _BLOCK_CALL})
            call_sites += 1
        elif (closure_sites < DEFAULT_MAX_CLOSURE_SITES
              and r < branch_prob + loop_prob + call_prob + DEFAULT_CLOSURE_PROB):
            block_types.append({"kind": _BLOCK_CLOSURE, "gen": rng.choice(CLOSURE_BURSTS)})
            closure_sites += 1
        else:
            block_types.append({"kind": _BLOCK_LEAF})

    target_labels = {}
    for tgt in branch_targets.values():
        target_labels.setdefault(tgt, f"L{tgt}")

    # Pass 2: expand each block into real isa_asm entries.
    entries = []
    for i, bt in enumerate(block_types):
        label = target_labels.get(i)
        kind = bt["kind"]
        if kind == _BLOCK_LEAF:
            w = extra_blocks(rng) if extra_blocks else None
            entries.append((label, w if w is not None else _gen_leaf_word(rng, max_delay_mantissa, max_wait_mantissa)))
        elif kind == _BLOCK_BRANCH:
            cond = bt["cond"]
            tgt_label = target_labels[branch_targets[i]]
            entries.append((label, (lambda L, cond=cond, tgt_label=tgt_label: asm.branch(cond, L[tgt_label]))))
        elif kind == _BLOCK_LOOP:
            reg, count, body_len = bt["reg"], bt["count"], bt["body_len"]
            loop_label = f"loopbody_{i}"
            entries.append((label, asm.ldi(reg, count)))
            for j in range(body_len):
                entries.append((loop_label if j == 0 else None,
                                 _gen_leaf_word(rng, max_delay_mantissa, max_wait_mantissa, forbid_write_reg=reg)))
            entries.append((None, (lambda L, loop_label=loop_label, reg=reg: asm.loop_(L[loop_label], reg))))
        elif kind == _BLOCK_JR:
            reg = bt["reg"]
            tgt_label = target_labels[branch_targets[i]]
            entries.append((label, (lambda L, reg=reg, tgt_label=tgt_label: asm.ldi(reg, L[tgt_label]))))
            entries.append((None, asm.jr(reg)))
        elif kind == _BLOCK_CALL:
            entries.append((label, (lambda L: asm.call(L["sub_1"]))))
        elif kind == _BLOCK_CLOSURE:
            burst = bt["gen"](rng, f"cc{i}")
            first_label, first_word = burst[0]
            assert first_label is None or label is None, "burst's first entry can't carry a label here"
            entries.append((label or first_label, first_word))
            entries.extend(burst[1:])
        else:
            raise AssertionError(f"unhandled block kind {kind!r}")

    entries.append((None, asm.halt()))

    if call_sites > 0:
        depth = rng.randint(1, asm.RET_DEPTH)
        for k in range(1, depth + 1):
            sub_len = rng.randint(3, 10)
            call_at = rng.randint(1, sub_len - 1) if k < depth else None
            for j in range(sub_len):
                entries.append((f"sub_{k}" if j == 0 else None,
                                _gen_leaf_word(rng, max_delay_mantissa, max_wait_mantissa)))
                if j == call_at:
                    entries.append((None, (lambda L, k=k: asm.call(L[f"sub_{k + 1}"]))))
            entries.append((None, asm.ret()))

    words = asm.assemble(entries, origin)
    assert origin + len(words) <= PROGRAM_WORD_LIMIT, f"seed {seed}: program has {len(words)} words, limit {PROGRAM_WORD_LIMIT}"
    return words


_OPCODE_NAMES = {
    asm.OP_NOP: "NOP", asm.OP_HALT: "HALT", asm.OP_RET: "RET", asm.OP_BRANCH: "BRANCH",
    asm.OP_LDI: "LDI", asm.OP_SET: "SET", asm.OP_OUT: "OUT", asm.OP_IN: "IN",
    asm.OP_SHIFT: "SHIFT", asm.OP_DELAY: "DELAY", asm.OP_WAIT: "WAIT", asm.OP_TESTBIT: "TESTBIT",
    asm.OP_OUTB: "OUTB", asm.OP_INB: "INB", asm.OP_LOAD: "LOAD", asm.OP_STORE: "STORE",
    asm.OP_LOOP: "LOOP", asm.OP_CMP: "CMP", asm.OP_LOADX: "LOADX",
    asm.OP_XOR: "XOR", asm.OP_ADD: "ADD",
    asm.OP_RR: "RR", asm.OP_ALUI: "ALUI", asm.OP_ALUI2: "ALUI2", asm.OP_CMPI: "CMPI",
    asm.OP_THREAD: "THREAD",
}


def disassemble(word: int) -> str:
    """Field-level disassembly for failure artifacts and triage. Field
    positions are the inverse of isa_asm.py's encoders (deliberately not
    golden_model._decode, so a decode bug in the model can't hide in its
    own trace). Reserved opcodes show as ILLEGAL(n)."""
    opcode = (word >> 11) & 0x1F
    rest = word & 0x7FF
    name = _OPCODE_NAMES.get(opcode)
    if name is None:
        return f"ILLEGAL({opcode}) operand={rest:#05x}"
    rd = (rest >> 9) & 0x3
    pin = (rest >> 6) & 0x7
    bit5 = (rest >> 5) & 0x1
    if opcode in (asm.OP_NOP, asm.OP_HALT, asm.OP_RET):
        return name if rest == 0 else f"{name} operand={rest:#05x}"
    if opcode == asm.OP_BRANCH:
        cond = ("JMP", "BEQ", "BNE", "CALL")[rest & 0x3]
        return f"{cond} {(rest >> 2) & 0x1FF}"
    if opcode == asm.OP_LDI:
        return f"LDI R{rd}, {rest & 0xFF:#04x}"
    if opcode == asm.OP_SET:
        mode = ("leave", "pp", "od", "in")[rd]
        return f"SET pin{pin}, {mode}, {bit5}"
    if opcode in (asm.OP_OUT, asm.OP_IN):
        return f"{name} R{rd}"
    if opcode == asm.OP_SHIFT:
        return f"SHIFT R{rd}, {'R' if rest & 1 else 'L'}"
    if opcode == asm.OP_DELAY:
        m = rest & 0x1FF
        return f"DELAY {m}<<{rd * 5} (={m << (rd * 5)} cycles)"
    if opcode == asm.OP_WAIT:
        m = rest & 0x1F
        timeout = "none" if m == 0 else f"{m}<<{rd * 5}={m << (rd * 5)}"
        return f"WAIT pin{pin}=={bit5}, timeout {timeout}"
    if opcode == asm.OP_TESTBIT:
        return f"TESTBIT R{rd}, bit{rest & 0x7}"
    if opcode in (asm.OP_OUTB, asm.OP_INB):
        return f"{name} R{rd}, pin{pin}, bit{7 if bit5 else 0}"
    if opcode in (asm.OP_LOAD, asm.OP_STORE):
        return f"{name} R{rd}, [{rest & 0x1FF}]"
    if opcode == asm.OP_LOOP:
        return f"LOOP {(rest >> 2) & 0x1FF}, R{rest & 0x3}"
    if opcode in (asm.OP_CMP, asm.OP_LOADX, asm.OP_XOR, asm.OP_ADD):
        return f"{name} R{rd}, R{(rest >> 7) & 0x3}"
    if opcode == asm.OP_RR:
        fn = rest & 0x7
        rs = (rest >> 7) & 0x3
        if fn == asm.RR_JR:
            return f"JR R{rs}, page {(rest >> 3) & 1}"
        if fn > asm.RR_JR:
            return f"ILLEGAL(RR fn {fn}) operand={rest:#05x}"
        return f"{('AND', 'OR', 'SUB', 'MOV', 'STOREX')[fn]} R{rd}, R{rs}"
    if opcode == asm.OP_THREAD:
        cond = rest & 0x3
        return (f"TSTART {(rest >> 2) & 0x1FF}", "TSTOP", "TID", f"ILLEGAL(THREAD cond 3) operand={rest:#05x}")[cond]
    if opcode in (asm.OP_ALUI, asm.OP_ALUI2, asm.OP_CMPI):
        sel = (rest >> 8) & 1
        mn = {asm.OP_ALUI: ("ANDI", "ORI"), asm.OP_ALUI2: ("XORI", "ADDI"), asm.OP_CMPI: ("CMPI", "CMPLTI")}[opcode][sel]
        return f"{mn} R{rd}, {rest & 0xFF:#04x}"
    return f"{name} operand={rest:#05x}"


def words_to_text(words: list[int]) -> str:
    lines = [f"{i:3d}: {w:#06x}  {disassemble(w)}" for i, w in enumerate(words)]
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seed", type=int, required=True)
    args = ap.parse_args()
    prog = generate_program(args.seed)
    print(f"# seed={args.seed}, {len(prog)} words")
    print(words_to_text(prog))
