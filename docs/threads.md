# Two hardware threads

Status: **draft** (2026-12). The core runs two independent instruction
streams, thread 0 and thread 1, so the chip can work two protocols at
once: a UART-to-SPI bridge, an I2C target answering while a UART logs,
a USB keyboard and an LED chain. One opcode (29, `THREAD`) starts,
stops and identifies threads. A program that never executes `THREAD`
behaves exactly as on a single-thread core, cycle for cycle.

## What each thread has, and what they share

| Per thread | Shared |
|---|---|
| PC | program and data memory (1 KB SRAM) |
| R0-R3 | protocol pins, their sticky drive modes, `uo_out` |
| the flag | the serial engine |
| the 4-entry return stack and its count | `HOST_STATUS`/`HOST_ERROR` |
| the `DELAY`/`WAIT`/`SRX` countdown timer | the sticky debug flags (illegal opcode, return-stack misuse) |

Registers are not shared: thread 1's R0 is a different register from
thread 0's R0. Threads talk through data memory (`STORE`/`LOAD`,
`STOREX`/`LOADX`) -- a mailbox byte, a ring buffer.

## Thread states

Each thread is **stopped** or **running**. A running thread is either
**ready** (its next instruction can be fetched) or **parked** in a
blocking instruction (`DELAY`, `WAIT`, `STX` while the engine is full,
`SRX` with nothing received) that has not finished.

- After reset and boot, thread 0 runs from word 0 and thread 1 is
  stopped. Both threads' registers, flags and return stacks reset to 0,
  as isa.md states for the single-thread core.
- `HALT` stops the thread that executes it. The other thread, if
  running, carries on. With both stopped nothing executes any more,
  exactly as `HALT` on a single-thread core; a stopped thread can be
  restarted only by the other thread's `TSTART` (or by reset).

## The `THREAD` opcode (29)

Branch format, `opcode(5) | addr(9) | cond(2)`:

| cond | name | effect |
|---|---|---|
| `00` | `TSTART addr` | the **other** thread runs from word `addr`: its PC = `addr`, its return stack emptied (count 0; entries unchanged), any blocking instruction it was parked in abandoned. Its R0-R3, flag and timer keep their values. Works whether it was stopped or running. |
| `01` | `TSTOP` | the other thread stops, abandoning any parked instruction. `addr` ignored. On an already stopped thread it does nothing. |
| `10` | `TID` | flag = the executing thread's number (0 or 1). `addr` ignored. Lets one subroutine serve both threads. |
| `11` | -- | illegal: `NOP` + illegal-opcode flag. |

An abandoned instruction has no effect at all: no register, flag, byte
taken from the serial engine or byte queued to it.

## Scheduling and timing

The single-port SRAM serves one instruction's fetch and memory access
at a time, so the threads take turns at **instruction** granularity,
each instruction still being `FETCH_LO`, `FETCH_HI`, `EXECUTE`.

1. **One thread running:** identical to a single-thread core. Every
   instruction takes 3 cycles, `DELAY N` 3+N, a `WAIT` holds `EXECUTE`
   until its pin condition or timeout -- the timing in isa.md and
   protocol_timing.md holds exactly.
2. **Both ready:** strict alternation, one instruction each. Each
   thread then runs one instruction every 6 cycles.
3. **A blocking instruction while the other thread is ready parks**
   instead of holding `EXECUTE`: on its first `EXECUTE` cycle the
   instruction is evaluated as usual; if it cannot finish, its thread
   parks and the other thread's next instruction starts the next cycle.
   A thread already holding `EXECUTE` (because the other was not ready)
   parks in the cycle after the other's condition is latched (rule 4:
   a latch made in a cycle is seen from the next cycle on).
4. **A parked instruction keeps running in the background.** Its timer
   counts every cycle from its own first `EXECUTE` cycle, its `WAIT`
   pin is sampled every cycle (the same synchronized level a running
   `WAIT` reads), and its `STX`/`SRX` watch the engine.
   The first cycle its condition holds (pin level reached, timer
   expired, engine slot free, byte or end received) -- the same cycle
   in which a single-thread core would have committed it -- is latched,
   together with the outcome (for `WAIT`, met or timed out; condition
   met still wins a tie). Later changes of the pin do not undo it. The
   latch takes effect at the end of that cycle: from the next cycle the
   thread counts as ready (rule 6).
5. **Resuming:** once its condition is latched, a parked thread is
   ready again. When it is next scheduled it does not fetch: it
   finishes the parked instruction in one `EXECUTE` cycle (two for an
   `SRX` that received a byte, if the cycle before was the other
   thread's `LOAD`/`LOADX` -- both write a register), committing
   the latched outcome (writes Rd for `SRX`, the flag, queues `STX`'s
   byte), then continues normally.
6. **Turn order:** at every instruction boundary (a commit or a park)
   the other thread goes next if it is ready (including a parked one
   whose condition is latched); otherwise the same thread continues if
   it is ready; otherwise the core idles until either is, and the first
   to become ready runs. A thread just started by `TSTART` is ready at
   that boundary, so it runs next.

**What this means for pin timing.** With one thread running, nothing
changes. With both running, count the instructions between two pin
events of a thread, `n` (the instruction that makes the second event
included, the first excluded):

- every one of the `n` instructions is followed or preceded by one of
  the other thread's, so the interval grows by **3 cycles per
  instruction**: `3n` on top of the single-thread figure when the other
  thread never blocks;
- a `DELAY` or `WAIT` among them counts real time from its own first
  `EXECUTE` cycle and, once done, waits **at most 4 more cycles** (the
  other thread's instruction in progress, then one cycle to finish; 5
  for an `SRX` resumed straight after the other thread's `LOAD`).

So an interval of `n` instructions containing one parked `DELAY N`
lasts between the single-thread time + `3n + 1` (finishing a parked
instruction costs one `EXECUTE` cycle of its own) and + `3n + 4`; when
the other thread is itself parked, closer to the single-thread time.
Example: `SET` high, `DELAY 100`, `SET` low is 106 cycles alone and,
measured with a busy second thread, 115 (bound 113-116). Firmware written for one thread keeps its
timing when the other thread spends its time parked (waiting on a bus
edge, a byte or a `DELAY`); against a busy one, its `DELAY` constants
must allow the extra 3 cycles per instruction. Exact-timing protocols
(WS2812, bit-banged CAN with resync) should run with the other thread
stopped or parked.

## Engine ownership

The serial engine is one resource. `SCFG`/`STX`/`SRX`/`SRD` from both
threads go to the same engine; only one thread should use it.

## Cost

A second PC (9 bits), four more registers (32), flag, return stack and
count (40), timer (24), saved instruction word and parked-state bits,
a second pin read port, and the scheduler. About 1k cells -- small next
to the 8x4 tile budget.
