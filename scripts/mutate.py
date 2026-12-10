#!/usr/bin/env python3
"""
mutate.py -- mutation-testing gate for the protocol-emulator RTL. Port of
the sibling 5-Stage-Pipelined-RISC-V-Processor project's
ooo/scripts/mutate.py (same structure, same discipline).

Answers what "regression passes" alone can't: would the suite actually
catch a real bug, or does it just not currently see one? Each mutant is a
targeted break of a guard/behavior this project has a documented reason
to care about (a past real bug, a mutation already hand-run during
development, or a hazard docs/isa.md / docs/architecture.md calls out) --
not blind operator mutation.

Must run in the parent orchestrating session, never delegated to a
subagent: a subagent must never grade its own output.

Per mutant: save original text, apply edits (all-or-nothing; a missing
old_string = "error", never silently skipped), rebuild, run directed
suite + <seeds> random differential seeds + the board testbench
(protocol firmware against slave models), classify killed/survived,
then UNCONDITIONALLY restore in try/finally. The first suite that fails
kills the mutant; the rest are skipped (they can't un-kill it).

Mutants run in parallel, --jobs at a time. Each job has its own copy of
the tree (src, test, firmware, ...) in a temporary directory, so the
repository's own src/ is never edited and jobs never share a build dir.

Usage:
    mutate.py [--seeds N] [--only ID[,ID...]] [--jobs N]

Exit 0 iff score >= SCORE_THRESHOLD and nothing errored.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_BIN  = REPO_ROOT / ".venv" / "bin"

DEFAULT_SEEDS   = 50
SCORE_THRESHOLD = 0.80
REPORT_OUT      = REPO_ROOT / "mutation_results.json"
SUITE_TIMEOUT_S = 300  # a mutant that hangs the suite counts as killed, not a stalled gate
# what each job copies of the repository (paths the suites read)
TREE_DIRS = ("src", "test", "firmware", "spec_tests", "scripts", "docs", "formal")
TREE_IGNORE = shutil.ignore_patterns("sim_build", "results*.xml", "regression_artifacts",
                                     "gate_level_netlist.v", "__pycache__", "*.vcd", "*.fst",
                                     "coverage.dat", ".triage.lock")

MUTANTS = [
    dict(
        id=1, file="io/cycle_counter.v",
        desc="revert DELAY/WAIT counter pre-decrement on load",
        hazard="DELAY 3+N timing off-by-one",
        bug_ref="commit 1121ccc (real bug, found by test_delay_timing)",
        edits=[("count <= (shifted == 24'd0) ? 24'd0 : (shifted - 24'd1);",
                "count <= shifted;")],
    ),
    dict(
        id=2, file="io/pin_ctrl.v",
        desc="drop one synchronizer flop on pin_read",
        hazard="uio input sync depth (architecture.md: every input 2-flop synced)",
        bug_ref="hand mutation during WAIT/IN/INB random-stimulus work",
        edits=[("assign pin_read   = uio_in_ff2[pin_index];",
                "assign pin_read   = uio_in_ff1[pin_index];")],
    ),
    dict(
        id=3, file="cpu/core.v",
        desc="INB bit7 captures inverted pin value",
        hazard="INB receive-path bit capture",
        bug_ref="hand mutation during WAIT/IN/INB review",
        edits=[("? {pin_read, ra_data[6:0]}", "? {!pin_read, ra_data[6:0]}")],
    ),
    dict(
        id=4, file="cpu/core.v",
        desc="a fifth nested CALL no longer sets call_ret_misuse_flag",
        hazard="return-stack overflow diagnosability (isa.md Branch format)",
        bug_ref="test_call_ret_fifth_call_overflows (v1: nested CALL with a depth-1 register)",
        edits=[("if (ret_depth == `RET_DEPTH) call_ret_misuse_flag <= 1'b1;",
                "if (1'b0) call_ret_misuse_flag <= 1'b1;")],
    ),
    dict(
        id=5, file="cpu/core.v",
        desc="orphan RET no longer sets call_ret_misuse_flag",
        hazard="orphan-RET diagnosability (isa.md Branch format)",
        bug_ref="test_ret_without_call_misuse_flag",
        edits=[("if (!return_valid) call_ret_misuse_flag <= 1'b1;",
                "if (1'b0) call_ret_misuse_flag <= 1'b1;")],
    ),
    dict(
        id=6, file="cpu/core.v",
        desc="WAIT tie: timeout wins over condition-met",
        hazard="WAIT boundary rule (isa.md: condition-met wins on expiry cycle)",
        bug_ref="docs/isa.md WAIT row",
        edits=[("`OP_WAIT:    flag_q[cur] <= wait_met_eff ? 1'b0 : 1'b1;",
                "`OP_WAIT:    flag_q[cur] <= (wait_has_timeout && cnt_expired) ? 1'b1 : (wait_met_eff ? 1'b0 : 1'b1);")],
    ),
    dict(
        id=7, file="cpu/core.v",
        desc="LOADX writeback dropped (only LOAD arms pending writeback)",
        hazard="LOAD/LOADX trailing writeback (architecture.md Pipeline)",
        bug_ref="docs/architecture.md FETCH_LO/FETCH_HI/EXECUTE",
        edits=[("if (opcode == `OP_LOAD || opcode == `OP_LOADX) begin",
                "if (opcode == `OP_LOAD) begin")],
    ),
    dict(
        id=8, file="cpu/core.v",
        desc="opcode 30 treated as recognized (no illegal flag)",
        hazard="illegal-opcode detection boundary (isa.md Undefined opcode)",
        bug_ref="test_illegal_opcode_sets_flag (25 before ISA v2, 29 before the threads)",
        edits=[("wire opcode_recognized = (opcode <= 5'd29) &&",
                "wire opcode_recognized = (opcode <= 5'd30) &&")],
    ),
    dict(
        id=9, file="io/pin_ctrl.v",
        desc="open-drain oe polarity inverted",
        hazard="open-drain drive semantics (isa.md SET row)",
        bug_ref="test_open_drain_release / test_open_drain_drive_low",
        edits=[("(is_pp || (is_od && !drv[gi]))", "(is_pp || (is_od && drv[gi]))")],
    ),
    dict(
        id=10, file="cpu/core.v",
        desc="boot byte-address counter wraps at 1023 instead of saturating",
        hazard="boot-stream overflow corrupting address 0 (architecture.md LOAD)",
        bug_ref="docs/architecture.md 'saturates at 1023, does not wrap'",
        edits=[("wire [9:0] boot_addr_next = (boot_addr == 10'd1023) ? boot_addr : boot_addr + 10'd1;",
                "wire [9:0] boot_addr_next = boot_addr + 10'd1;")],
    ),
    dict(
        id=11, file="cpu/core.v",
        desc="LOOP writes the shared flag",
        hazard="flag-writer set stays CMP/TEST-bit/WAIT only (isa.md LOOP row)",
        bug_ref="test_loop_does_not_touch_flag",
        edits=[("`OP_TESTBIT: flag_q[cur] <= ra_data[w_bitidx];",
                "`OP_TESTBIT: flag_q[cur] <= ra_data[w_bitidx];\n                `OP_LOOP:    flag_q[cur] <= loop_taken;")],
    ),
    dict(
        id=12, file="cpu/core.v",
        desc="SHIFT left rotates instead of zero-filling",
        hazard="SHIFT vacated bit always 0 (isa.md SHIFT row)",
        bug_ref="docs/isa.md SHIFT row",
        edits=[("{ra_data[6:0], 1'b0}", "{ra_data[6:0], ra_data[7]}")],
    ),
    dict(
        id=13, file="io/pin_ctrl.v",
        desc="HOST_ERROR driver enabled before START's falling edge",
        hazard="uio[6] driver contention with host (architecture.md LOAD)",
        bug_ref="docs/architecture.md 'seen START fall' gate",
        edits=[("assign uio_oe[gi]  = mode_load ? 1'b0 : seen_start_fall;",
                "assign uio_oe[gi]  = mode_load ? 1'b0 : 1'b1;")],
    ),
    dict(
        id=14, file="io/pin_ctrl.v",
        desc="seen_start_fall latched from mode_load-gated start_fall",
        hazard="HOST_ERROR permanently undrivable (START fall only seen after LOAD exit)",
        bug_ref="real bug, found by test_host_error_gated_until_start_fall",
        edits=[("else if (!mode_load && start_fall_raw) seen_start_fall <= 1'b1;",
                "else if (start_fall) seen_start_fall <= 1'b1;")],
    ),
    # 15-17: survivors of a blind operator-mutation sample (VAL scrub,
    # 2026-10) -- real gaps no curated mutant covered.
    dict(
        id=15, file="io/pin_ctrl.v",
        desc="HOST_STATUS output never enabled (uio_oe[5] stuck 0)",
        hazard="chip cannot talk to the host at all",
        bug_ref="blind-mutation survivor; tests read uio_out ignoring uio_oe",
        edits=[("        assign uio_oe[gi]  = 1'b1;\n        assign uio_out[gi] = drv[gi];",
                "        assign uio_oe[gi]  = 1'b0;\n        assign uio_out[gi] = drv[gi];")],
    ),
    dict(
        id=16, file="io/pin_ctrl.v",
        desc="runtime SET HOST_STATUS never reaches the pin (LOAD ack still works)",
        hazard="firmware-driven host handshake (architecture.md Host handshake)",
        bug_ref="targeted hypothesis H2; survived directed + random before the handshake test",
        edits=[("        assign uio_oe[gi]  = 1'b1;\n        assign uio_out[gi] = drv[gi];",
                "        assign uio_oe[gi]  = 1'b1;\n        assign uio_out[gi] = mode_load ? drv[gi] : 1'b0;")],
    ),
    dict(
        id=17, file="io/pin_ctrl.v",
        desc="host_go_fall misfires while HOST_GO is still high (boot ack drops early)",
        hazard="LOAD-mode write-commit handshake (architecture.md LOAD)",
        bug_ref="blind-mutation survivor",
        edits=[("assign host_go_fall = mode_load && !uio_in_ff2[4] &&  host_go_prev;",
                "assign host_go_fall = mode_load && !uio_in_ff2[4] ||  host_go_prev;")],
    ),
    dict(
        id=18, file="io/cycle_counter.v",
        desc="DELAY/WAIT counter sized 20 bits (WAIT's reach) instead of 24 (DELAY's)",
        hazard="DELAY exponent 3 with mantissa >= 32 wraps and ends ~1M cycles early",
        bug_ref="red-team agent survivor rt01 (ledger 20261004-094108)",
        edits=[("reg [23:0] count;", "reg [19:0] count;")],
    ),
    dict(
        id=19, file="cpu/core.v",
        desc="LOAD boot echo updated on HOST_GO fall instead of with the write",
        hazard="echo lags the HOST_STATUS ack the spec says it is valid at",
        bug_ref="red-team agent survivor rt02 (ledger 20261004-094108)",
        edits=[("            uo_out_reg <= boot_addr_next[7:0];\n            load_ack   <= 1'b1;",
                "            load_ack   <= 1'b1;"),
               ("if (host_go_fall) load_ack <= 1'b0;",
                "if (host_go_fall) begin\n              load_ack   <= 1'b0;\n              uo_out_reg <= boot_addr[7:0];\n            end")],
    ),
    dict(
        id=20, file="cpu/core.v",
        desc="WAIT has-timeout computed in 16 bits",
        hazard="WAIT exponent 3 with an even mantissa becomes unbounded",
        bug_ref="red-team survivor rt03 (orchestrator cycle C20261010-064758)",
        edits=[("  wire        wait_has_timeout   = (w_wait_mant != 5'd0);",
                "  wire [15:0] wait_timeout_cycles = {11'd0, w_wait_mant} << (w_exponent * `TIMEOUT_SHIFT);\n"
                "  wire        wait_has_timeout   = (wait_timeout_cycles != 16'd0);")],
    ),
    dict(
        id=21, file="io/cycle_counter.v",
        desc="expired compares count[19:0] instead of all 24 bits",
        hazard="DELAY exponent 3 with mantissa >= 32 ends ~1M cycles early",
        bug_ref="red-team survivor rt04 (orchestrator cycle C20261010-064758)",
        edits=[("  assign expired = load ? (shifted == 24'd0) : (count == 24'd0);",
                "  assign expired = load ? (shifted == 24'd0) : (count[19:0] == 20'd0);")],
    ),
    dict(
        id=22, file="cpu/core.v",
        desc="boot write dropped at address 1023",
        hazard="the 1024th boot byte is acked and echoed but never written",
        bug_ref="red-team survivor rt05 (orchestrator cycle C20261010-064758)",
        edits=[("        mem_we_c    = host_go_rise && !load_ack && !boot_full;",
                "        mem_we_c    = host_go_rise && !load_ack && (boot_addr != 10'd1023);")],
    ),
    dict(
        id=23, file="cpu/core.v",
        desc="over-run boot pulses still write (boot_full gate removed)",
        hazard="pulses after saturation rewrite byte 1023 instead of being no-ops",
        bug_ref="spec deviation raised by the red-team agent; RTL fixed with boot_full",
        edits=[("        mem_we_c    = host_go_rise && !load_ack && !boot_full;",
                "        mem_we_c    = host_go_rise && !load_ack;")],
    ),
    dict(
        id=24, file="cpu/core.v",
        desc="uo_out resets to 0xFF instead of 0",
        hazard="uo_out reset value (architecture.md I/O reset state); visible on the pins in LOAD",
        bug_ref="blind-mutation survivor of every simulation gate (formal-only kill); test_reset_pin_state",
        edits=[("      uo_out_reg            <= 8'd0;\n      pending_lx_writeback",
                "      uo_out_reg            <= 8'hFF;\n      pending_lx_writeback")],
    ),
    dict(
        id=25, file="cpu/core.v",
        desc="reset no longer clears a pending LOAD/LOADX writeback",
        hazard="a reset landing in a LOAD's trailing-writeback window lets it complete after restart",
        bug_ref="blind-mutation survivor of every simulation gate (formal-only kill); test_reset_during_pending_writeback",
        edits=[("      pending_lx_writeback  <= 1'b0;\n      pending_lx_rd",
                "      pending_lx_rd")],
    ),
    dict(
        id=26, file="cpu/core.v",
        desc="sequential next-PC computed in 8 bits (pc 255 wraps to 0)",
        hazard="words 256-511 unreachable by fall-through; pc[8] (docs/isa.md Branch row)",
        bug_ref="RTL-coverage hole: pc[8] never toggled; passed directed, spec and random; test_pc_upper_half",
        edits=[("                                      pc + 9'd1;",
                "                                      {1'b0, pc[7:0] + 8'd1};")],
    ),
    dict(
        id=27, file="cpu/core.v",
        desc="XOR computes Rd | Rs",
        hazard="XOR result (docs/isa.md XOR row): every CRC/checksum built on it",
        bug_ref="ISA extension 2026-10-23; test_xor, random differential",
        edits=[("        reg_w_data = ra_data ^ rb_data;",
                "        reg_w_data = ra_data | rb_data;")],
    ),
    dict(
        id=28, file="cpu/core.v",
        desc="ADD leaves the flag untouched (no carry out)",
        hazard="ADD's carry (docs/isa.md ADD row): multi-byte sums, BEQ/BNE on carry",
        bug_ref="ISA extension 2026-10-23; test_add_carry, random differential",
        edits=[("                `OP_ADD:     flag_q[cur] <= add_sum[8];\n", "")],
    ),
    dict(
        id=29, file="cpu/core.v",
        desc="XOR clears the flag",
        hazard="XOR must not touch the flag: a flag set before an XOR (CRC loops) survives it",
        bug_ref="ISA extension 2026-10-23; test_xor, random differential",
        edits=[("                `OP_ADD:     flag_q[cur] <= add_sum[8];",
                "                `OP_ADD:     flag_q[cur] <= add_sum[8];\n                `OP_XOR:     flag_q[cur] <= 1'b0;")],
    ),
    # ---- serial engine (docs/serial_engine.md), added with it 2026-11-04
    dict(
        id=30, file="io/ser_engine.v",
        desc="stuff bit one level late (after K+1 equal levels)",
        hazard="stuffing on line levels: USB's six 1s is K = 7, CAN's five equal bits K = 5",
        bug_ref="serial engine 2026-11-04; test_ser (usb_ref, test_can stuffing), test_usb_kbd",
        edits=[("wire stuff_due  = (stuff_k != 4'd0) && (run == stuff_k);",
                "wire stuff_due  = (stuff_k != 4'd0) && (run == stuff_k + 4'd1);")],
    ),
    dict(
        id=31, file="io/ser_engine.v",
        desc="receive NRZI decode inverted",
        hazard="NRZI: data 1 = no level change",
        bug_ref="serial engine 2026-11-04; test_ser_rx_usb_packets",
        edits=[("wire rx_data_bit = nrzi ? (rx_lvl == cur) : rx_lvl;",
                "wire rx_data_bit = nrzi ? (rx_lvl != cur) : rx_lvl;")],
    ),
    dict(
        id=32, file="io/ser_engine.v",
        desc="no edge resync on receive",
        hazard="a 1%-fast engine against an exact host drifts a bit in ~50 bits without resync",
        bug_ref="serial engine 2026-11-04; test_ser_rx_usb_packets (exact 1.5 Mbit/s host)",
        edits=[("          end else if (rx_edge) begin\n            tmr <= sample - 12'd1;                   // resync",
                "          end else if (1'b0) begin\n            tmr <= sample - 12'd1;                   // resync")],
    ),
    dict(
        id=33, file="io/ser_engine.v",
        desc="appended CRC not inverted",
        hazard="USB sends the CRC16 inverted (crc_inv); the residual check depends on it",
        bug_ref="serial engine 2026-11-04; test_ser_tx_usb_packet, test_usb_kbd",
        edits=[("(crc_msb ^ crc_inv)", "(crc_msb)")],
    ),
    dict(
        id=34, file="io/ser_engine.v",
        desc="EOP with one bit time of SE0, not two",
        hazard="USB EOP is SE0 for 2 bit times, then J",
        bug_ref="serial engine 2026-11-04; test_ser_tx_usb_packet (usb_ref EOP check)",
        edits=[("              eop_cnt <= 2'd1;                       // second SE0 bit time",
                "              eop_cnt <= 2'd1;                       // second SE0 bit time\n              out     <= {!idle_lvl, idle_lvl};")],
    ),
    dict(
        id=35, file="io/ser_engine.v",
        desc="end of packet signalled before the line is idle again",
        hazard="firmware would answer during the host's EOP (turnaround < 2 bit times)",
        bug_ref="serial engine 2026-11-04; test_usb_kbd turnaround check",
        edits=[("          end else if (at_se0 || rx_lvl != idle_lvl) begin",
                "          end else if (1'b0) begin")],
    ),
    dict(
        id=36, file="cpu/core.v",
        desc="STX never blocks",
        hazard="a byte queued while the holding slot is full overwrites it",
        bug_ref="serial engine 2026-11-04; test_ser_tx_usb_packet (back-to-back STX)",
        edits=[("wire stx_pending    = (opcode == `OP_STX) && ser_tx_full;",
                "wire stx_pending    = 1'b0;")],
    ),
    dict(
        id=37, file="cpu/core.v",
        desc="SRX reports flag 0 on end of packet / timeout",
        hazard="firmware can't tell a byte from the end of a packet",
        bug_ref="serial engine 2026-11-04; test_ser, test_usb_kbd",
        edits=[("                `OP_SRX:     flag_q[cur] <= !srx_avail_eff;",
                "                `OP_SRX:     flag_q[cur] <= 1'b0;")],
    ),
    dict(
        id=38, file="io/pin_ctrl.v",
        desc="engine drive does not override the sticky pin value",
        hazard="while transmitting the engine owns pins 0/1 whatever SET last did",
        bug_ref="serial engine 2026-11-04; test_ser, test_usb_kbd",
        edits=[("assign uio_out[gi] = ser_drv_oe[gi] ? ser_drv_out[gi] : drv[gi];",
                "assign uio_out[gi] = drv[gi];")],
    ),
    dict(
        id=39, file="io/ser_engine.v",
        desc="overrun never flagged",
        hazard="a byte lost because firmware read late must be visible",
        bug_ref="serial engine 2026-11-04; test_ser_rx_can_style_and_overrun",
        edits=[("if (rx_avail_r && !rx_take) overrun <= 1'b1;", "")],
    ),
    dict(
        id=40, file="io/ser_engine.v",
        desc="a cut-short packet (stuff error) counts as over at the first idle level",
        hazard="inside a USB packet J comes and goes: restarting there receives the rest as garbage",
        bug_ref="real bug, found by the parent and the spec-conformance agent 2026-11-06; "
                "test_ser_abandon_and_cut_packet",
        edits=[("                wait_kind   <= se0_mode ? W_SE0 : W_BITS;\n                crc_left    <= 5'd0;",
                "                wait_kind   <= W_NOW;\n                crc_left    <= 5'd0;")],
    ),
    # ISA v2 (docs/isa.md "ISA v2", 2026-12): one bug per new behaviour.
    dict(
        id=41, file="cpu/core.v",
        desc="SUB flag is the inverted borrow",
        hazard="SUB/BEQ as less-than (isa.md RR row)",
        bug_ref="test_rr_sub_borrow",
        edits=[("if (w_rr_fn == `RR_SUB) flag_q[cur] <= sub_diff[8];",
                "if (w_rr_fn == `RR_SUB) flag_q[cur] <= !sub_diff[8];")],
    ),
    dict(
        id=42, file="cpu/core.v",
        desc="CALL does not push the old top down",
        hazard="nested subroutines return to the wrong place (isa.md return stack)",
        bug_ref="test_call_ret_nested_four_deep",
        edits=[("                rs1_q[cur] <= retaddr;\n", "")],
    ),
    dict(
        id=43, file="cpu/core.v",
        desc="RET does not pop the bottom entry up",
        hazard="the fourth-deep return address is lost (isa.md return stack)",
        bug_ref="test_call_ret_nested_four_deep",
        edits=[("rs2_q[cur] <= ret_stk3;", "rs2_q[cur] <= 9'd0;")],
    ),
    dict(
        id=44, file="cpu/core.v",
        desc="STOREX addresses by Rd instead of Rs",
        hazard="indexed table/FIFO writes land elsewhere (isa.md RR row)",
        bug_ref="test_storex",
        edits=[("mem_addr_c  = `DATA_BASE + {2'b0, rb_data};\n            mem_we_c    = 1'b1;",
                "mem_addr_c  = `DATA_BASE + {2'b0, ra_data};\n            mem_we_c    = 1'b1;")],
    ),
    dict(
        id=45, file="cpu/core.v",
        desc="JR ignores its page bit",
        hazard="a jump table in words 256-511 is unreachable (isa.md RR row)",
        bug_ref="test_jr_jump_table",
        edits=[("is_jr        ? {w_jr_page, rb_data} :", "is_jr        ? {1'b0, rb_data} :")],
    ),
    dict(
        id=46, file="cpu/core.v",
        desc="CMPLTI is less-or-equal",
        hazard="range checks off by one at the boundary (isa.md CMPI row)",
        bug_ref="test_cmpi",
        edits=[("(ra_data < w_ldi_value)", "(ra_data <= w_ldi_value)")],
    ),
    dict(
        id=47, file="cpu/core.v",
        desc="ADDI leaves the flag alone",
        hazard="multi-byte add with a constant loses its carry (isa.md ALUI2 row)",
        bug_ref="test_alu_immediates",
        edits=[("`OP_ALUI2:   if (w_alui_sel) flag_q[cur] <= addi_sum[8];", "`OP_ALUI2:   ;")],
    ),
    dict(
        id=48, file="cpu/core.v",
        desc="ORI computes AND",
        hazard="ALUI select bit ignored (isa.md ALUI row)",
        bug_ref="test_alu_immediates",
        edits=[("w_alui_sel ? (ra_data | w_ldi_value)", "w_alui_sel ? (ra_data & w_ldi_value)")],
    ),
    dict(
        id=49, file="cpu/core.v",
        desc="RR functions 6 and 7 are not flagged illegal",
        hazard="illegal encodings undetected (isa.md Undefined opcode behavior)",
        bug_ref="test_illegal_rr_function_sets_flag",
        edits=[("!(opcode == `OP_RR && w_rr_fn[2:1] == 2'b11)", "1'b1")],
    ),
    dict(
        id=50, file="cpu/core.v",
        desc="MOV copies Rd to itself",
        hazard="register copy is a no-op (isa.md RR row)",
        bug_ref="test_rr_and_or_mov",
        edits=[("`RR_MOV: begin reg_w_en = 1'b1; reg_w_data = rb_data;", "`RR_MOV: begin reg_w_en = 1'b1; reg_w_data = ra_data;")],
    ),
    # Two hardware threads (docs/threads.md): one bug per scheduler /
    # isolation rule.
    dict(
        id=51, file="cpu/core.v",
        desc="deferred LOAD/LOADX writeback lands in the current thread's register",
        hazard="a thread's LOAD result written into the other thread's register file",
        bug_ref="test_random_threads; test_thread_mailbox_and_load_writeback",
        edits=[("wire       rf_wtid  = pending_lx_writeback ? pending_lx_tid : cur;",
                "wire       rf_wtid  = cur;")],
    ),
    dict(
        id=52, file="cpu/core.v",
        desc="a parked WAIT always latches 'condition met'",
        hazard="a parked WAIT that timed out reports success (threads.md rule 4)",
        bug_ref="test_random_threads",
        edits=[("met_q[k] <= bg_met[k];", "met_q[k] <= 1'b1;")],
    ),
    dict(
        id=53, file="cpu/core.v",
        desc="a blocked instruction parks even with the other thread not ready",
        hazard="single-thread timing broken; a lone thread parks into nothing (threads.md rule 3)",
        bug_ref="test.py timing tests; test_thread_parked_delay_bound",
        edits=[("wire park_now    = (state == S_EXECUTE) && !exec_done && !resuming && oth_ready;",
                "wire park_now    = (state == S_EXECUTE) && !exec_done && !resuming && run_q[oth];")],
    ),
    dict(
        id=54, file="cpu/core.v",
        desc="TSTART keeps the other thread's return stack",
        hazard="a restarted thread's RET goes to its old caller (isa.md row 29)",
        bug_ref="test_random_threads",
        edits=[("                depth_q[oth] <= 3'd0;\n", "")],
    ),
    dict(
        id=55, file="cpu/core.v",
        desc="HALT stops both threads",
        hazard="one protocol's HALT kills the other (threads.md Thread states)",
        bug_ref="test_thread_start_private_registers",
        edits=[("run_q[cur] <= 1'b0;   // HALT stops this thread only",
                "begin run_q[0] <= 1'b0; run_q[1] <= 1'b0; end")],
    ),
    dict(
        id=56, file="cpu/core.v",
        desc="no alternation: the other thread gets a turn only at TSTART or HALT",
        hazard="one busy thread starves the other (threads.md rule 2/6)",
        bug_ref="test_thread_alternation",
        edits=[("            if (oth_ready_next) begin",
                "            if (oth_ready_next && (opcode == `OP_HALT || thr_start)) begin")],
    ),
    dict(
        id=57, file="cpu/core.v",
        desc="TID reports the other thread's number",
        hazard="a shared subroutine serves the wrong thread (isa.md row 29)",
        bug_ref="test_thread_tid_shared_subroutine",
        edits=[("`OP_THREAD:  if (w_cond == `TH_TID) flag_q[cur] <= cur;",
                "`OP_THREAD:  if (w_cond == `TH_TID) flag_q[cur] <= !cur;")],
    ),
    dict(
        id=58, file="cpu/core.v",
        desc="thread 0's DELAY/WAIT/SRX also reloads thread 1's timer",
        hazard="a parked thread's timeout restarted by the other thread",
        bug_ref="test_random_threads",
        edits=[("      .load    (cnt_load && cur),", "      .load    (cnt_load),")],
    ),
]


def _bash(cmd: str, test_dir: Path, timeout: int = SUITE_TIMEOUT_S) -> subprocess.CompletedProcess:
    # Own process group so a timeout kills make, vvp and all, not just bash.
    # Use the local .venv when there is one (cocotb needs Python <= 3.13);
    # in CI the tools are installed in the job's own Python instead.
    activate = f"source {VENV_BIN}/activate && " if (VENV_BIN / "activate").exists() else ""
    pr = subprocess.Popen(["bash", "-c", f"{activate}{cmd}"], cwd=test_dir,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True)
    try:
        out, err = pr.communicate(timeout=timeout)
        return subprocess.CompletedProcess(pr.args, pr.returncode, out, err)
    except subprocess.TimeoutExpired:
        os.killpg(pr.pid, signal.SIGKILL)
        pr.communicate()
        return subprocess.CompletedProcess(pr.args, 124, "", f"TIMEOUT after {timeout}s")


def _failed(r: subprocess.CompletedProcess, test_dir: Path) -> bool:
    # Belt and braces: nonzero exit OR a <failure> in results.xml.
    xml = test_dir / "results.xml"
    return r.returncode != 0 or (xml.exists() and "<failure" in xml.read_text())


def make_tree(root: Path) -> Path:
    """A private copy of the tree for one job; returns its test dir."""
    for d in TREE_DIRS:
        if (REPO_ROOT / d).exists():
            shutil.copytree(REPO_ROOT / d, root / d, ignore=TREE_IGNORE, symlinks=True)
    return root / "test"


def rebuild(test_dir: Path) -> bool:
    # Build-only target, so a mutant that makes a test fail (a real kill)
    # is never misreported as a build error.
    r = _bash("rm -rf sim_build results.xml && make sim_build/rtl/sim.vvp", test_dir)
    if r.returncode != 0:
        print(f"ERROR: rebuild failed\n{r.stdout}\n{r.stderr}", file=sys.stderr)
        return False
    return True


def run_fast_sample(seeds: int, test_dir: Path, board: bool = True,
                    stop_on_fail: bool = True) -> tuple[bool, str]:
    """Directed (incl. UART end-to-end), random differential (one thread
    and two), and -- unless
    board=False -- the board testbench (loopback self-test, two-chip UART
    link, I2C, SPI against slave models). A mutant survives only if all
    of them pass; with stop_on_fail the suites after the first failure
    are skipped (reported as SKIP)."""
    suites = [("directed", "rm -f results.xml && make"),
              ("seeds", f"rm -f results.xml && SEEDS={seeds} make random"),
              # two hardware threads: every commit replayed on golden_threads.py
              ("threads", f"rm -f results.xml && SEEDS={seeds} make threads")]
    if board:
        # Separate toplevel and build dir: rebuild it from the (mutated) src.
        suites.append(("board", "rm -rf sim_build/board results.xml && make board"))
    results = {}
    for name, cmd in suites:
        if stop_on_fail and not all(results.values()):
            results[name] = None
            continue
        results[name] = not _failed(_bash(cmd, test_dir), test_dir)
    detail = " ".join(f"{k}={'SKIP' if v is None else 'PASS' if v else 'FAIL'}"
                      for k, v in results.items())
    return all(v is not False for v in results.values()), detail


def apply_edits(path: Path, edits: list[tuple[str, str]]) -> tuple[bool, str]:
    text = path.read_text()
    for old, new in edits:
        if old not in text:
            return False, f"old_string not found: {old[:80]!r}"
        text = text.replace(old, new)
    path.write_text(text)
    return True, ""


def _row(m: dict, status: str, detail: str) -> dict:
    return {**{k: m[k] for k in ("id", "file", "desc", "hazard", "bug_ref")},
            "status": status, "detail": detail}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=DEFAULT_SEEDS)
    ap.add_argument("--only", type=str, default=None, help="comma-separated mutant ids")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1,
                    help="mutants run at once, each in its own tree copy (default: CPU count)")
    ap.add_argument("--no-board", action="store_true",
                    help="skip the board testbench suite (faster, weaker)")
    args = ap.parse_args()
    only = {int(x) for x in args.only.split(",")} if args.only else None
    mutants = [m for m in MUTANTS if only is None or m["id"] in only]

    dirty = subprocess.run(["git", "diff", "--quiet", "--", "src"], cwd=REPO_ROOT).returncode
    if dirty:
        print("ERROR: src/ has uncommitted changes -- refusing to run: the baseline would "
              "test a tree you didn't mean to, and 'restore' would write the dirty text back. "
              "Commit or stash first.", file=sys.stderr)
        return 1

    jobs = max(1, min(args.jobs, len(mutants)))
    suites = f"directed + SEEDS={args.seeds} + threads" + ("" if args.no_board else " + board")
    with tempfile.TemporaryDirectory(prefix="mutate_") as tmp:
        trees = [make_tree(Path(tmp) / f"job{i}") for i in range(jobs)]

        # the baseline runs every suite, not stopping at a failure
        print(f"[mutate] baseline check ({suites}) ...", flush=True)
        if not rebuild(trees[0]):
            return 1
        ok, detail = run_fast_sample(args.seeds, trees[0], board=not args.no_board,
                                     stop_on_fail=False)
        if not ok:
            print(f"ERROR: baseline fails ({detail}) -- aborting; every verdict would be "
                  "meaningless against a failing baseline.", file=sys.stderr)
            return 1
        print(f"[mutate] baseline clean ({detail}); {len(mutants)} mutants, "
              f"{jobs} jobs\n", flush=True)

        free = list(trees)
        lock = threading.Lock()

        def run_one(m: dict) -> dict:
            with lock:
                test_dir = free.pop()
            path = test_dir.parent / "src" / m["file"]
            original = path.read_text()
            try:
                ok, err = apply_edits(path, m["edits"])
                if not ok:
                    row = _row(m, "error", err)
                elif not rebuild(test_dir):
                    row = _row(m, "error", "rebuild failed with mutant applied")
                else:
                    passed, detail = run_fast_sample(args.seeds, test_dir,
                                                     board=not args.no_board)
                    row = _row(m, "survived" if passed else "killed", detail)
            finally:
                path.write_text(original)
                with lock:
                    free.append(test_dir)
            print(f"[mutate] #{m['id']:2d} {m['file']:20s} {m['desc']}\n"
                  f"           -> {row['status'].upper()} ({row['detail']})", flush=True)
            return row

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(run_one, mutants))

    killed   = sum(r["status"] == "killed" for r in results)
    survived = sum(r["status"] == "survived" for r in results)
    errored  = sum(r["status"] == "error" for r in results)
    scored   = killed + survived
    score    = killed / scored if scored else 0.0

    W = 64
    print(f"\n{'=' * W}\nMutation Testing Report -- {len(mutants)} mutants\n{'=' * W}")
    for r in results:
        print(f"  #{r['id']:2d} [{r['status'].upper():8s}] {r['file']:20s} {r['desc']}")
    print("=" * W)
    print(f"Killed: {killed}  Survived: {survived}  Errored: {errored}")
    print(f"Mutation score: {score:.0%} (threshold: {SCORE_THRESHOLD:.0%})")
    if survived:
        print("\nSURVIVED (real gaps -- suite would not catch this bug):")
        for r in results:
            if r["status"] == "survived":
                print(f"  #{r['id']} {r['file']}: {r['desc']} ({r['bug_ref']})")
    print("=" * W)

    report = {
        "mutants_total": len(mutants), "killed": killed, "survived": survived,
        "errored": errored, "score": score, "threshold": SCORE_THRESHOLD,
        "gate_pass": bool(score >= SCORE_THRESHOLD and errored == 0),
        "results": results,
    }
    REPORT_OUT.write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["gate_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
