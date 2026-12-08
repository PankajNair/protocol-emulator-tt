#!/usr/bin/env python3
"""
prove_equiv.py -- prove that the blind-mutation survivors recorded as
equivalent (blind_mutate.EQUIVALENT) really are: no input sequence from
reset makes the mutant chip's pins differ from the original's
(docs/VAL.md section 20).

    prove_equiv.py [--k K] [--only FILE:LINE ...]
    prove_equiv.py --controls        # negative control (CONTROLS below)
    prove_equiv.py --formal-only [--controls]

--formal-only does the same for the formal-only kills (mutants that
simulation missed and formal killed via an internal-signal prop): the
claim is that their difference never reaches the pins, per FORMAL_ONLY's
allowed-difference sets and invariants. Its --controls runs
FORMAL_ONLY_CONTROLS, pin-visible mutants through the same kind of
entries, and requires each to be rejected by a real counterexample.

Negative control: a prover that proves everything is worthless, so
--controls runs CONTROLS, mutants the campaign killed, each chosen to
exercise one part of the miter, and requires every one to be REFUTED: a
BMC from reset with only the pin and write asserts finds a real
counterexample. That search is exponential in depth (two chip copies
plus the SRAM array: depth 12 takes ~20 s, 14 ~2 min), so the controls
are mutants whose pin difference appears within --control-depth cycles.

Per mutant, a sequential miter of the whole chip:
  - gold = src/ as is, gate = src/ with the mutant applied. Each is
    flattened with yosys; the SRAM instance (u_mem) is cut out
    (`expose -evert`) and every flop is exposed as a port (`expose -dff`).
  - Both copies get the same inputs (ui_in, uio_in, ena, rst_n) and share
    one SRAM model (IHP's behavioral semantics as tied off in mem.v:
    enabled while rst_n, a read every cycle, write-through). The memory
    starts with arbitrary contents, the same for both; each copy has its
    own read register, equal at step 0. Only gold writes the array, which
    is exact because the miter also asserts that both copies issue the
    same writes.
  - Asserted every cycle (all must hold):
      pins:   uo_out equal, uio_oe equal, uio_out equal where uio_oe = 1
              (an output with its enable off never reaches the pad);
      writes: same write enable, and when writing, same address and data;
      (pins and writes are checked while rst_n is high: async2sync models
      reset synchronously, so in a reset's first cycle the flops are still
      arbitrary where silicon has already forced them; a reset-value
      difference shows on the pins the cycle after release anyway)
      state:  every exposed flop equal, except the per-mutant ALLOWED_DIFF
              set, plus per-mutant invariants about those flops.
    The state asserts are strengthening for induction; the pin and write
    asserts are the claim.
  - Proof: BMC from reset (the one assume: rst_n low at step 0) for K
    steps, then K-step induction. Both passing = equivalent for all time.

Results are recorded in formal/equiv_proofs.json together with a hash of
the RTL they were proven against; blind_mutate.py report calls a
survivor "proven equivalent" only while that hash still matches.

Exit 0 iff every selected mutant is PROVEN (with --controls: iff every
control is refuted).
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import blind_mutate  # noqa: E402

TOP = "tt_um_pankajnair_protocol_emulator"
PROOFS = ROOT / "formal" / "equiv_proofs.json"
RTL = ["cpu/isa_defs.v", "cpu/regfile.v", "io/cycle_counter.v", "cpu/core.v", "io/pin_ctrl.v", "io/ser_engine.v", "top.v"]
PINS_OUT = ("uo_out", "uio_out", "uio_oe")
MEM_BB = """(* blackbox *)
module mem (input wire clk, input wire rst_n, input wire [9:0] addr, input wire we,
            input wire [7:0] wdata, output wire [7:0] rdata);
endmodule
"""
S_LOAD, S_FETCH_LO, S_EXECUTE = "2'd0", "2'd1", "2'd3"

# Flops a mutant may legitimately hold different from the original, and
# the invariant that keeps the difference unobservable. Each invariant is
# itself asserted (and so proven), never assumed. "dr" is the SRAM read
# register pair, asserted equal unless listed.
CONTROLS = [
    # (mutant id, what it exercises)
    ("cpu/core.v:401:15861:CONST:\"8'd1\"", "uo_out compare at reset (killed by formal only)"),
    ("io/pin_ctrl.v:211:9189:CONST:\"1'd0\"", "uio_oe compare (HOST_STATUS enable)"),
    ("cpu/core.v:474:18484:REL:'!='", "a program executing from the shared SRAM (OUT taken for every other opcode)"),
    ("cpu/core.v:341:13323:DEL:';'", "write compare (STORE data; killed by simulation only)"),
]

ALLOWED_DIFF = {
    ("cpu/core.v", 323): (["dr"],
        # the default address is issued only in EXECUTE for non-memory
        # opcodes; that byte is in dr on EXECUTE's later cycles (decode
        # uses ir then) and in FETCH_LO (used only by a pending LOAD/LOADX
        # writeback, whose address is not the default); a reset during
        # such a read leaves it in LOAD (the SRAM holds dr while rst_n is
        # low), where mem_rdata is not read and every cycle reloads dr
        f"((dr_g == dr_m) || (g_u_core_state == {S_EXECUTE} && !g_u_core_entering_execute) || "
        f"(g_u_core_state == {S_FETCH_LO} && !g_u_core_pending_lx_writeback) || "
        f"(g_u_core_state == {S_LOAD})) && "
        # design invariant the step above needs: the deferred writeback
        # flag is set by a LOAD/LOADX commit and cleared in the FETCH_LO
        # that follows, so it is never seen in any other state
        f"(!g_u_core_pending_lx_writeback || g_u_core_state == {S_FETCH_LO}) && "
        # and: HALT commits on EXECUTE's first cycle, and that same edge
        # clears entering_execute, so a halted core decodes ir (the HALT
        # word), never the live SRAM byte
        "(!g_u_core_halted || !g_u_core_entering_execute)"),
    ("cpu/core.v", 391): (["u_core.ir", "u_ser.wr_addr_q", "u_ser.wr_data_q"],
        # ir is latched on EXECUTE's first cycle; until then nothing reads it
        f"((g_u_core_ir == m_u_core_ir) || (g_u_core_state != {S_EXECUTE}) || g_u_core_entering_execute) && "
        # but ser_k and the SCFG data decode from it every cycle, and the
        # engine registers them every clock; they are read only with wr_q
        "(!g_u_ser_wr_q || (g_u_ser_wr_addr_q == m_u_ser_wr_addr_q && "
        "g_u_ser_wr_data_q == m_u_ser_wr_data_q))"),
    ("cpu/core.v", 403): (["u_core.pending_lx_rd"],
        "(g_u_core_pending_lx_rd == m_u_core_pending_lx_rd) || !g_u_core_pending_lx_writeback"),
    # serial engine reset values (E_IDLE 0, E_RX 1, E_TX 2, E_EOP 3,
    # E_WAIT 4; wait_kind W_BITS 2). Leaving E_IDLE (into E_TX or E_RX)
    # loads each of these before it is read
    **{("io/ser_engine.v", n): ([f"u_ser.{r}"], f"(g_u_ser_{r} == m_u_ser_{r}) || g_u_ser_st == 3'd0")
       for n, r in ((197, "tmr"), (199, "cnt"), (200, "run"), (201, "cur"), (202, "byte_idx"))},
    # sh: E_TX loads it; E_RX starts at cnt 0 and shifts a bit in at the
    # top per data sample, so after cnt samples the top cnt bits are new
    # and the byte taken at cnt 7 ({bit, sh[7:1]}) is all new
    ("io/ser_engine.v", 198): (["u_ser.sh"],
        f"(g_u_ser_sh == m_u_ser_sh) || g_u_ser_st == 3'd0 || g_u_ser_st == 3'd4 || "
        "(g_u_ser_st == 3'd1 && g_u_ser_cnt <= 4'd7 && "
        "((g_u_ser_sh ^ m_u_ser_sh) & ~(8'hFF >> g_u_ser_cnt)) == 8'd0)"),
    # crc_left: read in E_TX (loaded on entry) and in E_WAIT's W_BITS idle
    # count (every entry with W_BITS zeroes it first)
    ("io/ser_engine.v", 203): (["u_ser.crc_left"],
        f"((g_u_ser_crc_left == m_u_ser_crc_left) || g_u_ser_st == 3'd0 || g_u_ser_st == 3'd1 || g_u_ser_st == 3'd3 || "
        "(g_u_ser_st == 3'd4 && (g_u_ser_wait_kind == 2'd0 || g_u_ser_wait_kind == 2'd1))) && "
        # design fact: wait_kind is never 3 (it would read crc_left like W_BITS)
        "g_u_ser_wait_kind != 2'd3"),
    # eop_cnt: read only in E_EOP, which E_TX enters with eop_cnt 0
    ("io/ser_engine.v", 204): (["u_ser.eop_cnt"], f"(g_u_ser_eop_cnt == m_u_ser_eop_cnt) || g_u_ser_st != 3'd3"),
    # wait_signal: read only in E_WAIT; every entry sets it
    ("io/ser_engine.v", 205): (["u_ser.wait_signal"], f"(g_u_ser_wait_signal == m_u_ser_wait_signal) || g_u_ser_st != 3'd4"),
    # tx_hold: read only while tx_full_r, which STX sets together with it
    ("io/ser_engine.v", 208): (["u_ser.tx_hold"], f"(g_u_ser_tx_hold == m_u_ser_tx_hold) || !g_u_ser_tx_full_r"),
    # out: reaches the pins only while own; every own <= 1 also sets out
    ("io/ser_engine.v", 211): (["u_ser.out"], f"(g_u_ser_out == m_u_ser_out) || !g_u_ser_own"),
    # rx_byte_r: SRX writes it to Rd only while rx_avail_r, set with it
    # own <= 1 on a stuff bit: E_TX enters with run 0, and the first bit
    # out sets own with run >= 1; own stays 1 until E_TX/E_EOP is left
    ("io/ser_engine.v", 323): ([], "g_u_ser_st != 3'd2 || g_u_ser_own || g_u_ser_run == 4'd0"),
    # own <= 1 at the start of EOP: own is 0 in E_TX only before the first
    # bit goes out (run 0, cnt 8), and EOP needs cnt 0
    ("io/ser_engine.v", 349): ([], "g_u_ser_st != 3'd2 || g_u_ser_own || (g_u_ser_run == 4'd0 && g_u_ser_cnt == 4'd8)"),
    # fill bit of the transmit shift: in E_TX the cnt bits still to send
    # (sh[cnt-1:0]) agree; in E_RX as for the reset value (198)
    ("io/ser_engine.v", 340): (["u_ser.sh"],
        # design fact: E_TX counts at most 8 bits left
        "(g_u_ser_st != 3'd2 || g_u_ser_cnt <= 4'd8) && ("
        "(g_u_ser_sh == m_u_ser_sh) || g_u_ser_st == 3'd0 || g_u_ser_st == 3'd3 || g_u_ser_st == 3'd4 || "
        "(g_u_ser_st == 3'd1 && g_u_ser_cnt <= 4'd7 && ((g_u_ser_sh ^ m_u_ser_sh) & ~(8'hFF >> g_u_ser_cnt)) == 8'd0) || "
        "(g_u_ser_st == 3'd2 && g_u_ser_cnt <= 4'd8 && ((g_u_ser_sh ^ m_u_ser_sh) & (8'hFF >> (4'd8 - g_u_ser_cnt))) == 8'd0))"),
    ("io/ser_engine.v", 212): (["u_ser.rx_byte_r"], f"(g_u_ser_rx_byte_r == m_u_ser_rx_byte_r) || !g_u_ser_rx_avail_r"),
}


# Formal-only kills (section 20): mutants simulation missed but formal
# killed, with no pin difference found within --control-depth cycles.
# Formal kills them because a prop checks an internal signal; these
# entries claim the difference never reaches the pins, and `--formal-only`
# proves it the same way as ALLOWED_DIFF. Invariants are over the gold
# copy's flops (g_*), the mutant's (m_*) and `rcnt`, a ghost counter of
# clock edges since reset was released (saturating at 3), all asserted.
S_FETCH_HI = "2'd2"
OP_SET, OP_OUTB, OP_DELAY, OP_WAIT, OP_LOAD, OP_LOADX, OP_SRX = 5, 12, 9, 10, 14, 18, 23


def _eq(n: str) -> str:
    return f"(g_{re.sub(r'\W', '_', n)} == m_{re.sub(r'\W', '_', n)})"


_G = lambda n: "g_" + re.sub(r"\W", "_", n)  # noqa: E731
_IR, _ST, _EE = _G("u_core.ir"), _G("u_core.state"), _G("u_core.entering_execute")
_OP = f"{_IR}[15:11]"
# the cycle counter is read only on the EXECUTE cycles after a DELAY or
# a timed WAIT loaded it (expired is combinational on the load cycle)
_COUNT_READ = (f"({_ST} == {S_EXECUTE} && !{_EE} && ({_OP} == 5'd{OP_DELAY} || "
               f"({_OP} == 5'd{OP_WAIT} && {_IR}[4:0] != 5'd0) || "
               # SRX shares the counter for its timeout (mantissa ir[6:0])
               f"({_OP} == 5'd{OP_SRX} && {_IR}[6:0] != 7'd0)))")
_SYNC = [f"u_pin_ctrl.{n}" for n in ("ui_in_ff1", "ui_in_ff2", "uio_in_ff1", "uio_in_ff2")]
# design facts out of reset: the cycle after release every flop holds its
# reset value; one cycle later the uio synchronizer still reads 0, so no
# START/HOST_GO edge can fire and the FSM is still in LOAD
RESET_FACTS = (
    f"(rcnt != 2'd0 || ({' && '.join(f'{_G(n)} == 8\'d0' for n in _SYNC)} && {_ST} == {S_LOAD} && "
    f"!{_G('u_core.load_ack')} && !{_G('u_pin_ctrl.start_prev')} && !{_G('u_pin_ctrl.host_go_prev')})) && "
    f"(rcnt > 2'd1 || ({_G('u_pin_ctrl.uio_in_ff2')} == 8'd0 && {_ST} == {S_LOAD})) && "
    # entering_execute is only ever set for EXECUTE's first cycle; ir is
    # the reset value until the first EXECUTE
    f"({_ST} == {S_EXECUTE} || !{_EE}) && ({_ST} != {S_LOAD} || {_IR} == 16'd0)"
)


def _setoutb_idempotent() -> str:
    """With exec_commit = (state == EXECUTE) || exec_done, a SET or OUTB
    held in ir is re-applied in the next FETCH_LO/FETCH_HI. That is a
    no-op iff the pin already holds what it would write; true, because
    nothing changes drv/mode/the source register in between (a pending
    LOAD writeback means ir is that LOAD, not a SET/OUTB)."""
    pin, aux, rd = f"{_IR}[8:6]", f"{_IR}[5]", f"{_IR}[10:9]"
    regs = lambda b: "(" + " : ".join(  # noqa: E731
        [f"{rd} == 2'd{r} ? {_G(f'u_core.u_regfile.regs[{r}]')}[{b}]" for r in range(3)]
        + [f"{_G('u_core.u_regfile.regs[3]')}[{b}]"]) + ")"
    terms = []
    for q in (0, 1, 2, 3, 5, 6, 7):  # drv[4] has no reader, so it is not a flop
        d = _G(f"u_pin_ctrl.drv[{q}]")
        terms.append(f"({_OP} != 5'd{OP_SET} || {pin} != 3'd{q} || {d} == {aux})")
        terms.append(f"({_OP} != 5'd{OP_OUTB} || {pin} != 3'd{q} || {d} == ({aux} ? {regs(7)} : {regs(0)}))")
    for q in (0, 1, 2, 3, 7):  # protocol pins with a mode register
        terms.append(f"({_OP} != 5'd{OP_SET} || {pin} != 3'd{q} || {rd} == 2'd0 || "
                     f"{_G(f'u_pin_ctrl.mode[{q}]')} == {rd})")
    pend = (f"(!{_G('u_core.pending_lx_writeback')} || {_OP} == 5'd{OP_LOAD} || "
            f"{_OP} == 5'd{OP_LOADX})")
    return f"(({_ST} != {S_FETCH_LO} && {_ST} != {S_FETCH_HI}) || ({' && '.join(terms)})) && {pend}"


FORMAL_ONLY = {
    # reset value of pc: LOAD never reads pc, and START's rise sets it to 0
    ("cpu/core.v", 389): (["u_core.pc"], f"{_eq('u_core.pc')} || {_ST} == {S_LOAD}"),
    # START's rise no longer re-zeroes pc: it is still 0 from reset
    ("cpu/core.v", 411): ([], f"{_ST} != {S_LOAD} || {_G('u_core.pc')} == 9'd0"),
    # reset value of ir_lo: overwritten by the first FETCH_HI before EXECUTE reads it
    ("cpu/core.v", 390): (["u_core.ir_lo"], f"{_eq('u_core.ir_lo')} || {_ST} != {S_EXECUTE}"),
    # entering_execute not reset: a stale 1 before the first EXECUTE makes
    # decode see {mem_rdata, ir_lo}, which nothing outside EXECUTE commits;
    # its only side effect is a counter load, overwritten before it is read
    # (and the serial engine's SCFG write registers, sampled every clock
    # but read only with wr_q)
    ("cpu/core.v", 392): (["u_core.entering_execute", "u_core.u_cycle_counter.count",
                           "u_ser.wr_addr_q", "u_ser.wr_data_q"],
        f"({_eq('u_core.entering_execute')} || {_ST} != {S_EXECUTE}) && "
        f"({_eq('u_core.u_cycle_counter.count')} || !{_COUNT_READ}) && "
        "(!g_u_ser_wr_q || (g_u_ser_wr_addr_q == m_u_ser_wr_addr_q && "
        "g_u_ser_wr_data_q == m_u_ser_wr_data_q))"),
    # exec_commit outside EXECUTE: the SET/OUTB in ir is re-applied, a no-op
    ("cpu/core.v", 201): ([], _setoutb_idempotent()),
    # start_fall has no consumer (core.v marks it unused); it is not a flop,
    # so nothing may differ
    ("io/pin_ctrl.v", 144): ([], "1'b1"),
    # count's reset value, and its load value when shifted == 0: the
    # instruction exits on the load cycle, and every later reader reloads first
    ("io/cycle_counter.v", 88): (["u_core.u_cycle_counter.count"],
        f"{_eq('u_core.u_cycle_counter.count')} || !{_COUNT_READ}"),
    ("io/cycle_counter.v", 90): (["u_core.u_cycle_counter.count"],
        f"{_eq('u_core.u_cycle_counter.count')} || !{_COUNT_READ}"),
    # synchronizer reset values: flushed by the inputs within 2 edges,
    # while the FSM is still in LOAD with no HOST_GO edge (RESET_FACTS)
    ("io/pin_ctrl.v", 105): (["u_pin_ctrl.ui_in_ff1", "u_pin_ctrl.ui_in_ff2"],
        f"({_eq('u_pin_ctrl.ui_in_ff1')} || rcnt == 2'd0) && ({_eq('u_pin_ctrl.ui_in_ff2')} || rcnt <= 2'd1)"),
    ("io/pin_ctrl.v", 106): (["u_pin_ctrl.ui_in_ff2"], f"{_eq('u_pin_ctrl.ui_in_ff2')} || rcnt == 2'd0"),
    # uio bit 0 only (the mutant resets to 8'd1): not START, not HOST_GO,
    # and pin_read in LOAD selects pin 5
    # The serial engine's rx_last samples pin 0 every clock, one cycle
    # behind uio_in_ff2; the engine is off (rx_en 0) until an SCFG, which
    # LOAD can't run
    ("io/pin_ctrl.v", 107): (["u_pin_ctrl.uio_in_ff1", "u_pin_ctrl.uio_in_ff2", "u_ser.rx_last"],
        f"({_eq('u_pin_ctrl.uio_in_ff1')} || (rcnt == 2'd0 && ((g_u_pin_ctrl_uio_in_ff1 ^ m_u_pin_ctrl_uio_in_ff1) & 8'hFE) == 8'd0)) && "
        f"({_eq('u_pin_ctrl.uio_in_ff2')} || (rcnt <= 2'd1 && ((g_u_pin_ctrl_uio_in_ff2 ^ m_u_pin_ctrl_uio_in_ff2) & 8'hFE) == 8'd0)) && "
        f"({_eq('u_ser.rx_last')} || rcnt <= 2'd2)"),
    ("io/pin_ctrl.v", 108): (["u_pin_ctrl.uio_in_ff2", "u_ser.rx_last"],
        f"({_eq('u_pin_ctrl.uio_in_ff2')} || (rcnt == 2'd0 && ((g_u_pin_ctrl_uio_in_ff2 ^ m_u_pin_ctrl_uio_in_ff2) & 8'hFE) == 8'd0)) && "
        f"({_eq('u_ser.rx_last')} || rcnt <= 2'd1)"),
    # edge-detector history reset values: with the synchronizer at 0 a
    # stale 1 can only fake a fall, and in LOAD with no ack pending
    # neither fall is consumed
    ("io/pin_ctrl.v", 135): (["u_pin_ctrl.start_prev"], f"{_eq('u_pin_ctrl.start_prev')} || rcnt == 2'd0"),
    ("io/pin_ctrl.v", 136): (["u_pin_ctrl.host_go_prev"], f"{_eq('u_pin_ctrl.host_go_prev')} || rcnt == 2'd0"),
    # the recognized-opcode bound moved down by one: SRD (24) still
    # executes, only the debug-only illegal_op_flag (no reader) differs
    ("cpu/core.v", 159): (["u_core.illegal_op_flag"], "1'b1"),
}

# Negative control for FORMAL_ONLY: mutants with a real pin difference
# (killed by simulation), each run through the table entry of its own
# site or a same-shaped one. A table that lets any of them through is
# too permissive, so `--formal-only --controls` requires none PROVEN.
FORMAL_ONLY_CONTROLS = [
    # (mutant id, FORMAL_ONLY key, or an explicit (allowed, invariant))
    ("io/pin_ctrl.v:107:4719:CONST:\"8'd255\"", ("io/pin_ctrl.v", 107)),  # START/HOST_GO bits too
    ("io/pin_ctrl.v:107:4705:DEL:';'", ("io/pin_ctrl.v", 107)),
    ("io/pin_ctrl.v:108:4745:CONST:\"8'd255\"", ("io/pin_ctrl.v", 108)),
    ("io/cycle_counter.v:90:4344:ARITH:'+'", ("io/cycle_counter.v", 90)),  # count loaded wrong, then read
    ("io/cycle_counter.v:90:4346:CONST:\"24'd2\"", ("io/cycle_counter.v", 90)),
    ("cpu/core.v:401:15861:CONST:\"8'd1\"",
     (["u_core.uo_out_reg"], f"{_eq('u_core.uo_out_reg')} || rcnt == 2'd0")),  # reset value on the pins
    ("cpu/core.v:402:15873:DEL:';'",
     (["u_core.pending_lx_writeback"], f"{_eq('u_core.pending_lx_writeback')} || rcnt == 2'd0")),
    ("io/pin_ctrl.v:145:6173:BIT:''", ([], "1'b1")),  # HOST_GO rise a cycle late
]


def rtl_sha() -> str:
    import hashlib
    h = hashlib.sha256()
    for f in RTL + ["mem/mem.v"]:
        h.update((ROOT / "src" / f).read_bytes())
    h.update(Path(__file__).read_bytes())  # the miter construction is part of the proof
    return h.hexdigest()[:16]


def record(results: dict[str, str], k: int) -> None:
    sha = rtl_sha()
    old = json.loads(PROOFS.read_text()) if PROOFS.exists() else {}
    keep = old.get("results", {}) if old.get("rtl_sha") == sha else {}
    keep.update(results)
    PROOFS.write_text(json.dumps({"rtl_sha": sha, "k": k, "results": dict(sorted(keep.items()))}, indent=1) + "\n")


def proven_ids() -> set[str]:
    """Mutant ids proven equivalent against the current RTL."""
    if not PROOFS.exists():
        return set()
    d = json.loads(PROOFS.read_text())
    if d.get("rtl_sha") != rtl_sha():
        return set()
    return {i for i, st in d["results"].items() if st == "PROVEN"}


def sid(name: str) -> str:
    return re.sub(r"\W", "_", name)


def build_chip(src: Path, module: str, out: Path) -> dict:
    (out.parent / "mem_bb.v").write_text(MEM_BB)
    files = " ".join(str(src / f) for f in RTL) + f" {out.parent / 'mem_bb.v'}"
    script = (f"read_verilog -sv {files}; hierarchy -top {TOP}; proc; flatten; "
              f"memory -nomap; memory_map; opt_clean; "
              f"expose -evert {TOP}/u_mem; expose -dff {TOP}; opt_clean; "
              f"rename {TOP} {module}; hierarchy -top {module}; "
              f"write_rtlil {out}; write_json {out.with_suffix('.json')}")
    r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"yosys build of {module} failed:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    ports = json.loads(out.with_suffix(".json").read_text())["modules"][module]["ports"]
    return {n: (p["direction"], len(p["bits"])) for n, p in ports.items()}


def miter(gp: dict, mp: dict, allowed: list[str], invariant: str | None) -> str:
    ins = [n for n, (d, _) in gp.items() if d == "input" and not n.startswith("u_mem.")]
    lines = ["module miter(" + ", ".join(f"input wire [{gp[n][1] - 1}:0] {n}" for n in ins) + ");"]
    sigs = [n for n, (d, _) in gp.items() if d == "output" or n.startswith("u_mem.")]
    for pre, ports in (("g", gp), ("m", mp)):
        for n in sigs:
            if n in ports:
                lines.append(f"  wire [{ports[n][1] - 1}:0] {pre}_{sid(n)};")
    lines.append("  reg [7:0] mem_arr [0:1023];")
    lines.append("  reg [7:0] dr_g, dr_m;")
    lines.append("  assign g_u_mem_rdata = dr_g;")
    lines.append("  assign m_u_mem_rdata = dr_m;")
    for pre, mod, ports in (("g", "chip_gold", gp), ("m", "chip_gate", mp)):
        conns = [f".{n}({n})" for n in ins]
        conns += [f".\\{n} ({pre}_{sid(n)})" for n in sigs if n in ports]
        lines.append(f"  {mod} {pre}_chip (" + ", ".join(conns) + ");")
    lines += [
        "  always @(posedge clk) begin",
        "    if (g_u_mem_rst_n && g_u_mem_we) begin",
        "      mem_arr[g_u_mem_addr] <= g_u_mem_wdata;",
        "      dr_g <= g_u_mem_wdata;",
        "    end else if (g_u_mem_rst_n) dr_g <= mem_arr[g_u_mem_addr];",
        "    if (m_u_mem_rst_n && m_u_mem_we) dr_m <= m_u_mem_wdata;",
        "    else if (m_u_mem_rst_n) dr_m <= mem_arr[m_u_mem_addr];",
        "  end",
        "  reg [1:0] rcnt;  // clock edges since reset was released, saturating",
        "  always @(posedge clk) rcnt <= !rst_n ? 2'd0 : (rcnt == 2'd3 ? 2'd3 : rcnt + 2'd1);",
        "  initial assume (!rst_n);",
        "  initial assume (dr_g == dr_m);",
        "  always @(*) begin",
        # Claims are checked out of reset only. async2sync models the async
        # reset synchronously: on the first cycle of a reset, flops still
        # hold arbitrary values that silicon would already have forced.
        # Nothing is lost: a reset-value difference is still on the pins
        # the cycle after release, and the SRAM ignores writes in reset.
        "    if (rst_n) begin",
        "      assert (g_uo_out == m_uo_out);",
        "      assert (g_uio_oe == m_uio_oe);",
        "      assert ((g_uio_out & g_uio_oe) == (m_uio_out & m_uio_oe));",
        "      assert (g_u_mem_rst_n == m_u_mem_rst_n);",
        "      assert (g_u_mem_we == m_u_mem_we);",
        "      if (g_u_mem_we) assert (g_u_mem_addr == m_u_mem_addr && g_u_mem_wdata == m_u_mem_wdata);",
        "    end",
        "`ifdef STRENGTHEN",
    ]
    for n, (d, _) in gp.items():
        if d == "output" and n not in PINS_OUT and not n.startswith("u_mem.") and n not in allowed:
            if n not in mp:
                raise RuntimeError(f"flop {n} missing in the mutant and not in ALLOWED_DIFF")
            lines.append(f"    assert (g_{sid(n)} == m_{sid(n)});")
    if "dr" not in allowed:
        lines.append("    assert (dr_g == dr_m);")
    if invariant:
        lines.append(f"    assert ({invariant});")
    lines += ["`endif", "  end", "endmodule", ""]
    return "\n".join(lines)


def smtbmc(smt2: Path, k: int, induction: bool) -> tuple[bool, str]:
    cmd = ["yosys-smtbmc", "-s", "z3", "-t", str(k)] + (["-i"] if induction else ["--presat"]) + [str(smt2)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    out = r.stdout + r.stderr
    return "Status: PASSED" in out, out


def prove(mu: dict, gold_il: Path, gp: dict, k: int, work: Path, refute_depth: int = 0,
          table: dict | None = None) -> tuple[str, str]:
    d = work / sid(mu["id"])
    d.mkdir()
    src = d / "src"
    shutil.copytree(ROOT / "src", src)
    f = src / mu["file"]
    f.write_text(blind_mutate.apply(f.read_text(), mu))
    mp = build_chip(src, "chip_gate", d / "gate.il")
    if table is None:
        allowed, inv = ALLOWED_DIFF.get((mu["file"], mu["line"]), ([], None))
    else:
        allowed, inv = table[(mu["file"], mu["line"])]
        # the claim's own facts hold only out of reset (async2sync)
        inv = f"!rst_n || (({inv}) && {RESET_FACTS})"
    (d / "miter.v").write_text(miter(gp, mp, allowed, inv))
    smt2 = {}
    for name, define in (("claims", ""), ("full", "-DSTRENGTHEN ")):
        smt2[name] = d / f"miter_{name}.smt2"
        script = (f"read_rtlil {gold_il}; read_rtlil {d / 'gate.il'}; read_verilog -sv {define}{d / 'miter.v'}; "
                  f"hierarchy -top miter; prep -flatten -top miter; async2sync; chformal -lower; dffunmap; "
                  f"write_smt2 -wires {smt2[name]}")
        r = subprocess.run(["yosys", "-q", "-p", script], capture_output=True, text=True)
        if r.returncode != 0:
            return "ERROR", (r.stdout + r.stderr)[-1500:]
    if refute_depth:
        # pins/writes only, from reset: a failure is a real, pin-visible counterexample
        ok, out = smtbmc(smt2["claims"], refute_depth, False)
        if not ok:
            return "REFUTED", ""
        return "NOT REFUTED", f"no pin/write difference within {refute_depth} cycles"
    # all asserts (claims + strengthening), base case then induction
    ok, out = smtbmc(smt2["full"], k, False)
    if not ok:
        return "INCONCLUSIVE", "strengthening assert fails from reset (an ALLOWED_DIFF entry is missing):\n" + \
            "\n".join(l for l in out.splitlines() if "Assert failed" in l)[:600]
    ok, out = smtbmc(smt2["full"], k, True)
    if not ok:
        return "INCONCLUSIVE", "induction step fails (strengthening too weak):\n" + \
            "\n".join(l for l in out.splitlines() if "Assert failed" in l)[:600]
    return "PROVEN", ""


def formal_only_controls(by_id: dict, a) -> int:
    missing = [c for c, _ in FORMAL_ONLY_CONTROLS if c not in by_id]
    if missing:
        sys.exit(f"[prove_equiv] control mutant(s) no longer generated: {missing}")
    work = Path(tempfile.mkdtemp(prefix="prove_equiv_ctl_"))
    try:
        gp = build_chip(ROOT / "src", "chip_gold", work / "gold.il")
        bad = 0
        for cid, entry in FORMAL_ONLY_CONTROLS:
            mu = by_id[cid]
            table = {(mu["file"], mu["line"]): FORMAL_ONLY[entry] if isinstance(entry, tuple) and
                     isinstance(entry[1], int) else entry}
            status, detail = prove(mu, work / "gold.il", gp, a.k, work, 0, table)
            # rejected only by a real counterexample, never by a tool error
            rejected = status == "INCONCLUSIVE" and "Assert failed" in detail
            bad += not rejected
            print(f"{'REJECTED' if rejected else 'NOT REJECTED':12s} {status:13s} "
                  f"{mu['file']}:{mu['line']:<4} {mu['group']:5s} {mu['desc']}", flush=True)
        n = len(FORMAL_ONLY_CONTROLS)
        print(f"[prove_equiv] formal-only controls: REJECTED {n - bad}/{n} pin-visible mutants (k={a.k})")
        return 0 if bad == 0 else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--k", type=int, default=20)
    ap.add_argument("--only", nargs="*", help="FILE:LINE sites")
    ap.add_argument("--keep", action="store_true", help="keep the work directory")
    ap.add_argument("--controls", action="store_true", help="negative control: CONTROLS must be refuted")
    ap.add_argument("--control-depth", type=int, default=12)
    ap.add_argument("-j", "--jobs", type=int, default=1, help="mutants proved in parallel")
    ap.add_argument("--formal-only", action="store_true",
                    help="prove the formal-only kills in FORMAL_ONLY never reach the pins")
    a = ap.parse_args()
    gen = blind_mutate.generate(0, 1)[0]
    by_id = {mu["id"]: mu for mu in gen}
    if a.controls and a.formal_only:
        return formal_only_controls(by_id, a)
    if a.controls:
        missing = [c for c, _ in CONTROLS if c not in by_id]
        if missing:
            sys.exit(f"[prove_equiv] control mutant(s) no longer generated: {missing}")
        muts = [by_id[c] for c, _ in CONTROLS]
    elif a.formal_only:
        rows = blind_mutate.load(blind_mutate.DEFAULT_OUT)
        sites = set(FORMAL_ONLY)
        if a.only:
            sites &= {(s.rsplit(":", 1)[0], int(s.rsplit(":", 1)[1])) for s in a.only}
        muts = [mu for mu in gen if (mu["file"], mu["line"]) in sites and mu["id"] in rows
                and rows[mu["id"]].get("status") == "ok" and rows[mu["id"]]["sim"] == "survived"
                and rows[mu["id"]]["formal"].startswith("killed")]
    else:
        # the campaign's survivors of every gate that EQUIVALENT explains
        rows = blind_mutate.load(blind_mutate.DEFAULT_OUT)
        sites = set(blind_mutate.EQUIVALENT)
        if a.only:
            sites &= {(s.rsplit(":", 1)[0], int(s.rsplit(":", 1)[1])) for s in a.only}
        muts = [mu for mu in gen if (mu["file"], mu["line"]) in sites and mu["id"] in rows
                and rows[mu["id"]].get("status") == "ok" and rows[mu["id"]]["sim"] == "survived"
                and rows[mu["id"]]["formal"] == "survived" and blind_mutate.equivalent(rows[mu["id"]])]
    work = Path(tempfile.mkdtemp(prefix="prove_equiv_"))
    try:
        gp = build_chip(ROOT / "src", "chip_gold", work / "gold.il")
        results = []
        recorded = {}

        def one(mu):
            return mu, prove(mu, work / "gold.il", gp, a.k, work, a.control_depth if a.controls else 0,
                             FORMAL_ONLY if a.formal_only else None)

        # each proof is its own yosys/z3 processes in its own directory, so
        # threads only wait; results are recorded and printed as they finish
        with ThreadPoolExecutor(max_workers=max(1, a.jobs)) as pool:
            for mu, (status, detail) in pool.map(one, muts) if a.jobs <= 1 else \
                    (f.result() for f in as_completed([pool.submit(one, mu) for mu in muts])):
                results.append(status)
                if not a.controls:
                    recorded[mu["id"]] = status
                    record(recorded, a.k)
                print(f"{status:15s} {mu['file']}:{mu['line']:<4} {mu['group']:5s} {mu['desc']}", flush=True)
                if detail:
                    print("    " + detail.replace("\n", "\n    "), flush=True)
        n = sum(s == "PROVEN" for s in results)
        if a.controls:
            ref = sum(s == "REFUTED" for s in results)
            print(f"[prove_equiv] controls: REFUTED {ref}/{len(results)} killed mutants (k={a.k})")
            return 0 if ref == len(results) else 1
        print(f"[prove_equiv] PROVEN {n}/{len(results)} equivalent (k={a.k})")
        return 0 if n == len(results) else 1
    finally:
        if a.keep:
            print(f"[prove_equiv] work dir: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
