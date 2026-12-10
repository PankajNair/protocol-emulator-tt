# SPDX-FileCopyrightText: © 2026 Pankaj Nair
# SPDX-License-Identifier: Apache-2.0
"""Random two-thread programs for test_random_threads.py (docs/threads.md).

Thread 0's code starts at word 0 with `TSTART t1`; thread 1's code follows
it. Each body is a random_gen.py program (same termination-by-construction
rules: forward branches and JRs, bounded LOOPs, subroutine chains at most
4 deep, every WAIT timed out, ending in HALT), plus THREAD instructions in
leaf positions:
  - thread 0: TSTART t1 (restart thread 1 from its first word), TSTOP,
    TID;
  - thread 1: TSTOP (stop thread 0), TID -- never TSTART, which would
    restart thread 0 and could ping-pong forever.
Every run of either thread is finite and both end stopped, so the core
halts. Both threads share data memory and pins, so their STOREs, SETs and
OUTs race; test_random_threads.py takes the commit order from the RTL.

    python3 test/random_threads.py --seed 7
"""

from __future__ import annotations

import random

import isa_asm as asm
import random_gen

MIN_BLOCKS = 15
MAX_BLOCKS = 45
THREAD_OP_PROB = 0.05


def _body(seed, rng_tag, origin, extra, max_delay_mantissa, max_wait_mantissa):
    return random_gen.generate_program(
        random.Random(f"threads:{rng_tag}:{seed}").randrange(2**31),
        min_blocks=MIN_BLOCKS, max_blocks=MAX_BLOCKS,
        max_delay_mantissa=max_delay_mantissa, max_wait_mantissa=max_wait_mantissa,
        origin=origin, extra_blocks=extra)


def generate_program(seed: int, max_delay_mantissa: dict | None = None,
                     max_wait_mantissa: dict | None = None) -> list[int]:
    def t0_extra(t1_origin):
        def f(rng):
            if rng.random() >= THREAD_OP_PROB:
                return None
            return rng.choice((asm.tstart(t1_origin), asm.tstop(), asm.tid()))
        return f

    def t1_extra(rng):
        if rng.random() >= THREAD_OP_PROB:
            return None
        return rng.choice((asm.tstop(), asm.tid()))

    # Thread 0's length does not depend on thread 1's address, so build it
    # once to learn its length, then again with the real address.
    probe = _body(seed, "t0", 1, t0_extra(0), max_delay_mantissa, max_wait_mantissa)
    t1_origin = 1 + len(probe)
    t0 = [asm.tstart(t1_origin)] + _body(seed, "t0", 1, t0_extra(t1_origin),
                                          max_delay_mantissa, max_wait_mantissa)
    assert len(t0) == t1_origin
    t1 = _body(seed, "t1", t1_origin, t1_extra, max_delay_mantissa, max_wait_mantissa)
    words = t0 + t1
    assert len(words) <= random_gen.PROGRAM_WORD_LIMIT, f"seed {seed}: {len(words)} words"
    return words


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seed", type=int, required=True)
    args = ap.parse_args()
    prog = generate_program(args.seed)
    print(f"# seed={args.seed}, {len(prog)} words")
    print(random_gen.words_to_text(prog))
