/*
 * Copyright (c) 2026 Pankaj Nair
 * SPDX-License-Identifier: Apache-2.0
 *
 * Sequencer FSM: LOAD -> FETCH_LO -> FETCH_HI -> EXECUTE -> (back to
 * FETCH_LO). Decode is combinational, merged into EXECUTE (no separate
 * decode cycle -- docs/architecture.md Pipeline). Owns PC, the
 * instruction register, the shared flag (CMP/TEST-bit/WAIT write it,
 * BRANCH reads it), return-address register + return-valid bit, the
 * illegal-opcode and CALL/RET-misuse sticky debug flags, and the
 * boot-mode byte-address counter used while in LOAD.
 *
 * Instantiates regfile.v and cycle_counter.v as internal datapath
 * children (tightly coupled to EXECUTE, narrow interfaces, no reason
 * to expose at the top level). Talks to mem.v (addr/we/wdata/rdata)
 * and pin_ctrl.v (pin_index-addressed drive/read + synchronized
 * host_go/start signals) as top-level siblings via top.v -- this
 * module doesn't know about physical pin timing or the memory macro's
 * technology, just logical read/write/drive requests.
 *
 * Instruction word timing: FETCH_LO issues addr=PC*2, so mem_rdata
 * holds the low byte throughout FETCH_HI (captured into `ir_lo`).
 * FETCH_HI issues addr=PC*2+1, so mem_rdata holds the high byte on
 * EXECUTE's first cycle only -- decode reads `{mem_rdata, ir_lo}`
 * live that one cycle (`entering_execute`), then latches it into `ir`
 * for any further cycles the same EXECUTE occupies (DELAY/WAIT
 * holding) -- mem_addr moves on to the next instruction's LOAD/STORE/
 * LOADX address that same first cycle, so mem_rdata can't be trusted
 * as "this instruction's high byte" past it.
 *
 * uo_out is driven directly here, not routed through pin_ctrl.v -- a
 * TT output-only pin needs no sync or direction logic. HOST_STATUS
 * during LOAD reuses the same set_en/pin_index/set_value path SET
 * uses at runtime (pin_index=5, driven continuously off `load_ack`
 * rather than pulsed) -- no dedicated port needed, pin_ctrl.v just
 * sees the same request from two different sources depending on
 * `mode_load`. "Hi-Z during LOAD" for the protocol pins falls out for
 * free: sticky drive-mode resets to input and no opcode (SET
 * included) executes during LOAD to change that.
 *
 * Uses src/cpu/isa_defs.v for every opcode value, field position, and
 * cond/mode value.
 * Not included in source_files yet -- not wired into top.v.
 */

`default_nettype none

// Relies on src/cpu/isa_defs.v's `define`s already being visible --
// no `include` here (portability: some synth flows don't share
// test/Makefile's -I search path). info.yaml/test/Makefile both list
// isa_defs.v first in source order so its macros are defined before
// this file is read, within the same compile invocation.

module protocol_cpu_core (
    input  wire        clk,
    input  wire        rst_n,

    // mem.v
    output wire [9:0]  mem_addr,
    output wire        mem_we,
    output wire [7:0]  mem_wdata,
    input  wire [7:0]  mem_rdata,

    // pin_ctrl.v
    output wire [2:0]  pin_index,
    output wire        set_en,
    output wire [1:0]  set_mode,
    output wire        set_value,
    output wire        outb_en,
    output wire        outb_bit,
    input  wire        pin_read,
    input  wire [7:0]  uio_sync,     // every synchronized uio level: a parked thread's WAIT pin
    input  wire [7:0]  ui_in_sync,
    input  wire        start_rise,
    input  wire        start_fall,   // unused here -- pin_ctrl.v's own driver-contention gate, not core.v's concern
    input  wire        host_go_rise,
    input  wire        host_go_fall,
    output wire        mode_load,

    // ser_engine.v (docs/serial_engine.md)
    output wire        ser_cfg_we,
    output wire [3:0]  ser_k,
    output wire [7:0]  ser_wdata,
    output wire        ser_tx_we,
    output wire        ser_rx_take,
    input  wire        ser_tx_full,
    input  wire        ser_rx_avail,
    input  wire        ser_rx_end,
    input  wire [7:0]  ser_rx_byte,
    input  wire [7:0]  ser_rd_data,

    // TT output-only pin, driven directly (docs/architecture.md).
    output wire [7:0]  uo_out
);

  // -----------------------------------------------------------------
  // FSM state.
  // -----------------------------------------------------------------
  localparam S_LOAD     = 3'd0;
  localparam S_FETCH_LO = 3'd1;
  localparam S_FETCH_HI = 3'd2;
  localparam S_EXECUTE  = 3'd3;
  localparam S_IDLE     = 3'd4;  // the running thread stopped, the other is parked and not yet ready

  reg [2:0] state;

  // -----------------------------------------------------------------
  // Core registers.
  // -----------------------------------------------------------------
  // Two hardware threads (docs/threads.md). Per-thread state lives in
  // two-entry arrays indexed by thread number; `cur` is the thread whose
  // instruction occupies FETCH_LO/FETCH_HI/EXECUTE. The plain names
  // below (pc, ir, flag, retaddr, ...) are the current thread's view.
  reg        cur;
  reg [8:0]  pc_q     [0:1];
  reg [15:0] ir_q     [0:1];
  reg        flag_q   [0:1];
  // Return stack, RET_DEPTH (4) entries per thread: rs0 is the top,
  // rs1-3 below it; depth counts the pending return addresses (0-4).
  reg [8:0]  rs0_q    [0:1];
  reg [8:0]  rs1_q    [0:1];
  reg [8:0]  rs2_q    [0:1];
  reg [8:0]  rs3_q    [0:1];
  reg [2:0]  depth_q  [0:1];
  // Thread state: running, parked in a blocking instruction, and (while
  // parked) the latched "condition met" plus its outcome -- met_q: WAIT
  // pin condition met / SRX byte available; end_q: SRX end of packet.
  reg        run_q    [0:1];
  reg        park_q   [0:1];
  reg        rdy_q    [0:1];
  reg        met_q    [0:1];
  reg        end_q    [0:1];

  reg [7:0]  ir_lo;
  reg        entering_execute;  // true for exactly the first cycle of an EXECUTE occupancy
  reg        resuming;          // EXECUTE is finishing cur's parked instruction (no fetch)

  wire       oth          = ~cur;
  wire [8:0] pc           = pc_q[cur];
  wire [15:0] ir          = ir_q[cur];
  wire       flag         = flag_q[cur];
  wire [8:0] retaddr      = rs0_q[cur];
  wire [8:0] ret_stk1     = rs1_q[cur];
  wire [8:0] ret_stk2     = rs2_q[cur];
  wire [8:0] ret_stk3     = rs3_q[cur];
  wire [2:0] ret_depth    = depth_q[cur];
  wire       return_valid = (ret_depth != 3'd0);
  wire       oth_ready    = run_q[oth] && (!park_q[oth] || rdy_q[oth]);
  reg        illegal_op_flag;
  reg        call_ret_misuse_flag;
  reg        halted;  // OP_HALT -- freezes the FSM, resumable only by
                       // external reset (docs/isa.md HALT row)

  reg [9:0]  boot_addr;
  // Set by the boot write to address 1023 (the 1024th pulse). Over-run
  // pulses after that are acked and echoed but write nothing --
  // docs/architecture.md LOAD: "further pulses are harmless no-ops".
  // Gating on boot_addr == 1023 alone would also drop that last real
  // write (red-team rt05), since the saturated counter stays at 1023.
  reg        boot_full;
  reg        load_ack;

  reg [7:0]  uo_out_reg;

  reg        pending_lx_writeback;
  reg [1:0]  pending_lx_rd;
  reg        pending_lx_tid;   // whose register the deferred LOAD/LOADX writes

  // -----------------------------------------------------------------
  // Instruction word for decode: live {mem_rdata, ir_lo} on EXECUTE's
  // first cycle, latched `ir` thereafter (see header comment).
  // -----------------------------------------------------------------
  wire [15:0] word = entering_execute ? {mem_rdata, ir_lo} : ir;

  wire [4:0] opcode      = word[`OPCODE_HI:`OPCODE_LO];
  wire [8:0] w_addr       = word[`ADDR_HI:`ADDR_LO];
  wire [1:0] w_cond       = word[`COND_HI:`COND_LO];
  wire [1:0] w_rd         = word[`RD_HI:`RD_LO];
  wire [8:0] w_imm        = word[`IMM_HI:`IMM_LO];
  wire [7:0] w_ldi_value  = word[`LDI_VALUE_HI:`LDI_VALUE_LO];
  wire [2:0] w_pin_index  = word[`PIN_INDEX_HI:`PIN_INDEX_LO];
  wire       w_aux_bit    = word[`PIN_AUX_BIT];
  wire [2:0] w_bitidx     = word[`BITIDX_HI:`BITIDX_LO];
  wire [1:0] w_exponent   = word[`RD_HI:`RD_LO];  // EXPONENT_W == RD_W
  wire [8:0] w_delay_mant = word[`IMM_HI:`IMM_LO];
  wire [4:0] w_wait_mant  = word[`WAIT_MANTISSA_HI:`WAIT_MANTISSA_LO];
  wire [1:0] w_loop_rd    = word[`LOOP_RD_HI:`LOOP_RD_LO];
  wire [1:0] w_rs         = word[`RS_HI:`RS_LO];
  wire       w_shift_dir  = word[`SHIFT_DIR_BIT];
  wire [1:0] w_srx_exp    = word[`SRX_EXP_HI:`SRX_EXP_LO];
  wire [6:0] w_srx_mant   = word[`SRX_MANT_HI:`SRX_MANT_LO];
  wire [2:0] w_rr_fn      = word[`RR_FN_HI:`RR_FN_LO];
  wire       w_jr_page    = word[`JR_PAGE_BIT];
  wire       w_alui_sel   = word[`ALUI_SEL_BIT];

  wire opcode_recognized = (opcode <= 5'd29) &&
                           !(opcode == `OP_RR && w_rr_fn[2:1] == 2'b11) &&
                           !(opcode == `OP_THREAD && w_cond == 2'b11);
  wire is_thread = (opcode == `OP_THREAD);
  wire is_rr     = (opcode == `OP_RR);
  wire is_storex = is_rr && (w_rr_fn == `RR_STOREX);
  wire is_jr     = is_rr && (w_rr_fn == `RR_JR);

  // -----------------------------------------------------------------
  // DELAY/WAIT/SRX countdown counters, one per thread. Declared before the regfile
  // write mux below (which reads `exec_done`) -- icarus enforces
  // declare-before-use for a wire referenced inside another wire's
  // continuous assignment within the same module, verilator doesn't;
  // keeping true source order rather than relying on the more lenient
  // tool's forward-reference tolerance.
  // -----------------------------------------------------------------
  wire        wait_has_timeout   = (w_wait_mant != 5'd0);
  wire        wait_condition_met = (pin_read == w_aux_bit);
  // SRX shares the counter for its timeout, with WAIT's
  // "zero mantissa = unbounded" rule.
  wire        srx_has_timeout    = (w_srx_mant != 7'd0);
  wire        srx_ready          = ser_rx_avail || ser_rx_end;

  wire        cnt_load     = entering_execute &&
                              ((opcode == `OP_DELAY) ||
                               (opcode == `OP_WAIT && wait_has_timeout) ||
                               (opcode == `OP_SRX && srx_has_timeout));
  wire [8:0]  cnt_mantissa = (opcode == `OP_DELAY) ? w_delay_mant :
                             (opcode == `OP_SRX)   ? {2'd0, w_srx_mant} : {4'd0, w_wait_mant};
  wire [1:0]  cnt_exponent = (opcode == `OP_SRX) ? w_srx_exp : w_exponent;
  // One countdown per thread: a parked thread's keeps counting while the
  // other thread runs. Each loads only on its own thread's EXECUTE entry.
  wire        cnt_expired0, cnt_expired1;
  wire        cnt_expired = cur ? cnt_expired1 : cnt_expired0;

  cycle_counter u_cycle_counter (
      .clk     (clk),
      .rst_n   (rst_n),
      .load    (cnt_load && !cur),
      .mantissa(cnt_mantissa),
      .exponent(cnt_exponent),
      .expired (cnt_expired0)
  );

  cycle_counter u_cycle_counter1 (
      .clk     (clk),
      .rst_n   (rst_n),
      .load    (cnt_load && cur),
      .mantissa(cnt_mantissa),
      .exponent(cnt_exponent),
      .expired (cnt_expired1)
  );

  wire delay_pending = (opcode == `OP_DELAY) && !cnt_expired;
  wire wait_pending   = (opcode == `OP_WAIT) && !wait_condition_met &&
                          !(wait_has_timeout && cnt_expired);
  wire stx_pending    = (opcode == `OP_STX) && ser_tx_full;
  wire srx_pending    = (opcode == `OP_SRX) && !srx_ready &&
                          !(srx_has_timeout && cnt_expired);
  // Finishing a parked instruction commits its latched outcome in one
  // cycle -- one cycle later only for an SRX that received a byte while
  // a LOAD/LOADX writeback holds the register write port that cycle.
  wire resume_wport = (opcode == `OP_SRX) && met_q[cur];
  wire exec_done = resuming ? !(pending_lx_writeback && resume_wport)
                            : (!delay_pending && !wait_pending && !stx_pending && !srx_pending);
  wire exec_commit = (state == S_EXECUTE) && exec_done;
  // Blocked with the other thread ready: park instead of holding EXECUTE.
  wire park_now    = (state == S_EXECUTE) && !exec_done && !resuming && oth_ready;

  // Outcome a commit uses: live (as on a single-thread core), or the
  // one latched while the instruction was parked.
  wire wait_met_eff  = resuming ? met_q[cur] : wait_condition_met;
  wire srx_avail_eff = resuming ? met_q[cur] : ser_rx_avail;
  wire srx_take_eff  = resuming ? (met_q[cur] || end_q[cur]) : 1'b1;

  // -----------------------------------------------------------------
  // Regfile.
  // -----------------------------------------------------------------
  reg  [1:0] reg_a_sel;
  reg  [1:0] reg_b_sel;
  wire [7:0] ra_data;
  wire [7:0] rb_data;

  always @(*) begin
    reg_a_sel = w_rd;
    reg_b_sel = w_rs;
    case (opcode)
      `OP_LOOP: reg_a_sel = w_loop_rd;
      default:  ;
    endcase
  end

  // Regfile write mux: EXECUTE-cycle writebacks (most opcodes) or a
  // deferred LOAD/LOADX writeback landing in the *next* instruction's
  // FETCH_LO (docs/architecture.md -- SRAM read has 1-cycle latency,
  // address only known once EXECUTE decodes it).
  reg  [1:0] reg_w_sel;
  reg  [7:0] reg_w_data;
  reg        reg_w_en;

  // ADD's 9-bit sum: low byte to Rd, bit 8 (carry out) to the flag.
  wire [8:0] add_sum = {1'b0, ra_data} + {1'b0, rb_data};
  // RR SUB: low byte to Rd, bit 8 (borrow, Rs > Rd) to the flag.
  wire [8:0] sub_diff = {1'b0, ra_data} - {1'b0, rb_data};
  // ADDI: ALUI2 with imm[8] = 1.
  wire [8:0] addi_sum = {1'b0, ra_data} + {1'b0, w_ldi_value};

  always @(*) begin
    reg_w_sel  = w_rd;
    reg_w_data = 8'd0;
    reg_w_en   = 1'b0;
    case (opcode)
      `OP_LDI: begin
        reg_w_en   = 1'b1;
        reg_w_data = w_ldi_value;
      end
      `OP_IN: begin
        reg_w_en   = 1'b1;
        reg_w_data = ui_in_sync;
      end
      `OP_SHIFT: begin
        reg_w_en   = 1'b1;
        reg_w_data = (w_shift_dir == `SHIFT_LEFT) ? {ra_data[6:0], 1'b0}
                                                   : {1'b0, ra_data[7:1]};
      end
      `OP_INB: begin
        reg_w_en   = 1'b1;
        reg_w_data = (w_aux_bit == `BITSEL_BIT7) ? {pin_read, ra_data[6:0]}
                                                  : {ra_data[7:1], pin_read};
      end
      `OP_LOOP: begin
        reg_w_en   = 1'b1;
        reg_w_sel  = w_loop_rd;
        reg_w_data = ra_data - 8'd1;
      end
      `OP_XOR: begin
        reg_w_en   = 1'b1;
        reg_w_data = ra_data ^ rb_data;
      end
      `OP_ADD: begin
        reg_w_en   = 1'b1;
        reg_w_data = add_sum[7:0];
      end
      `OP_SRX: begin
        reg_w_en   = srx_avail_eff;  // end/timeout: Rd unchanged
        reg_w_data = ser_rx_byte;
      end
      `OP_SRD: begin
        reg_w_en   = 1'b1;
        reg_w_data = ser_rd_data;
      end
      `OP_RR: begin
        case (w_rr_fn)
          `RR_AND: begin reg_w_en = 1'b1; reg_w_data = ra_data & rb_data; end
          `RR_OR:  begin reg_w_en = 1'b1; reg_w_data = ra_data | rb_data; end
          `RR_SUB: begin reg_w_en = 1'b1; reg_w_data = sub_diff[7:0];     end
          `RR_MOV: begin reg_w_en = 1'b1; reg_w_data = rb_data;           end
          default: ;  // STOREX, JR, illegal 6/7: no register write
        endcase
      end
      `OP_ALUI: begin
        reg_w_en   = 1'b1;
        reg_w_data = w_alui_sel ? (ra_data | w_ldi_value) : (ra_data & w_ldi_value);
      end
      `OP_ALUI2: begin
        reg_w_en   = 1'b1;
        reg_w_data = w_alui_sel ? addi_sum[7:0] : (ra_data ^ w_ldi_value);
      end
      default: ;
    endcase
  end

  // The deferred LOAD/LOADX writeback lands the cycle after its commit,
  // whatever that cycle is (the next FETCH_LO, a resuming EXECUTE -- which
  // then waits a cycle, see exec_done -- or IDLE); it is never a fresh
  // EXECUTE, which is always preceded by FETCH_LO/FETCH_HI.
  wire       rf_we    = pending_lx_writeback || ((state == S_EXECUTE) && exec_done && reg_w_en);
  wire [1:0] rf_waddr = pending_lx_writeback ? pending_lx_rd : reg_w_sel;
  wire [7:0] rf_wdata = pending_lx_writeback ? mem_rdata : reg_w_data;
  wire       rf_wtid  = pending_lx_writeback ? pending_lx_tid : cur;

  regfile u_regfile (
      .clk    (clk),
      .rst_n  (rst_n),
      .ra_addr({cur, reg_a_sel}),
      .ra_data(ra_data),
      .rb_addr({cur, reg_b_sel}),
      .rb_data(rb_data),
      .rw_addr({rf_wtid, rf_waddr}),
      .rw_data(rf_wdata),
      .rw_en  (rf_we)
  );

  // -----------------------------------------------------------------
  // Branch / LOOP / CALL / RET target resolution.
  // -----------------------------------------------------------------
  wire branch_taken = (opcode == `OP_BRANCH) &&
                       ((w_cond == `COND_JMP) ||
                        (w_cond == `COND_BEQ && flag) ||
                        (w_cond == `COND_BNE && !flag) ||
                        (w_cond == `COND_CALL));
  wire is_call = (opcode == `OP_BRANCH) && (w_cond == `COND_CALL);
  wire is_ret  = (opcode == `OP_RET);

  wire [7:0] loop_result = ra_data - 8'd1;
  wire       loop_taken  = (opcode == `OP_LOOP) && (loop_result != 8'd0);

  wire [8:0] next_pc = branch_taken ? w_addr :
                       is_ret       ? retaddr :
                       loop_taken   ? w_addr :
                       is_jr        ? {w_jr_page, rb_data} :
                                      pc + 9'd1;

  // -----------------------------------------------------------------
  // mem.v address/write-data mux.
  // -----------------------------------------------------------------
  reg [9:0] mem_addr_c;
  reg       mem_we_c;
  reg [7:0] mem_wdata_c;

  always @(*) begin
    mem_addr_c  = 10'd0;
    mem_we_c    = 1'b0;
    mem_wdata_c = 8'd0;
    case (state)
      S_LOAD: begin
        mem_addr_c  = boot_addr;
        mem_we_c    = host_go_rise && !load_ack && !boot_full;
        mem_wdata_c = ui_in_sync;
      end
      S_FETCH_LO: mem_addr_c = {pc, 1'b0};
      S_FETCH_HI: mem_addr_c = {pc, 1'b1};
      S_EXECUTE: begin
        case (opcode)
          `OP_LOAD:  mem_addr_c = `DATA_BASE + {1'b0, w_imm};
          `OP_LOADX: mem_addr_c = `DATA_BASE + {2'b0, rb_data};
          `OP_STORE: begin
            mem_addr_c  = `DATA_BASE + {1'b0, w_imm};
            mem_we_c    = 1'b1;
            mem_wdata_c = ra_data;
          end
          `OP_RR: if (w_rr_fn == `RR_STOREX) begin
            mem_addr_c  = `DATA_BASE + {2'b0, rb_data};
            mem_we_c    = 1'b1;
            mem_wdata_c = ra_data;
          end
          default: ;
        endcase
      end
      default: ;
    endcase
  end

  assign mem_addr  = mem_addr_c;
  assign mem_we    = mem_we_c;
  assign mem_wdata = mem_wdata_c;

  // -----------------------------------------------------------------
  // pin_ctrl.v request mux: LOAD-mode HOST_STATUS ack (continuous,
  // pin_index=5) vs. running-mode SET/OUTB (pulsed on exec_commit).
  // -----------------------------------------------------------------
  assign pin_index = (state == S_LOAD) ? 3'd5 : w_pin_index;
  assign set_en    = (state == S_LOAD) ? 1'b1 : (exec_commit && opcode == `OP_SET);
  assign set_mode  = (state == S_LOAD) ? 2'd0 : w_rd;
  assign set_value = (state == S_LOAD) ? load_ack : w_aux_bit;
  assign outb_en   = exec_commit && (opcode == `OP_OUTB);
  assign outb_bit  = (w_aux_bit == `BITSEL_BIT7) ? ra_data[7] : ra_data[0];
  assign mode_load = (state == S_LOAD);

  // -----------------------------------------------------------------
  // ser_engine.v strobes, pulsed on exec_commit like SET/OUTB. ser_k
  // is live decode (SRD reads it combinationally in EXECUTE).
  // -----------------------------------------------------------------
  assign ser_cfg_we  = exec_commit && (opcode == `OP_SCFG);
  assign ser_k       = word[`SER_K_HI:`SER_K_LO];
  assign ser_wdata   = ra_data;
  assign ser_tx_we   = exec_commit && (opcode == `OP_STX);
  assign ser_rx_take = exec_commit && (opcode == `OP_SRX) && srx_take_eff;

  // -----------------------------------------------------------------
  // uo_out: boot-mode address echo, or runtime OUT.
  // -----------------------------------------------------------------
  wire [9:0] boot_addr_next = (boot_addr == 10'd1023) ? boot_addr : boot_addr + 10'd1;

  assign uo_out = uo_out_reg;

  // -----------------------------------------------------------------
  // Parked threads, evaluated every cycle in the background from their
  // own saved instruction word (docs/threads.md rule 4): the first cycle
  // the blocking condition holds is latched with its outcome.
  // -----------------------------------------------------------------
  wire [1:0] bg_done, bg_met;
  genvar t;
  generate
    for (t = 0; t < 2; t = t + 1) begin : g_bg
      wire [15:0] bw   = ir_q[t];
      wire [4:0]  bop  = bw[`OPCODE_HI:`OPCODE_LO];
      wire        bexp = (t == 0) ? cnt_expired0 : cnt_expired1;
      wire        bpin = (uio_sync[bw[`PIN_INDEX_HI:`PIN_INDEX_LO]] == bw[`PIN_AUX_BIT]);
      wire        bwto = (bw[`WAIT_MANTISSA_HI:`WAIT_MANTISSA_LO] != 5'd0) && bexp;
      wire        bsto = (bw[`SRX_MANT_HI:`SRX_MANT_LO] != 7'd0) && bexp;
      assign bg_done[t] = (bop == `OP_DELAY) ? bexp :
                          (bop == `OP_WAIT)  ? (bpin || bwto) :
                          (bop == `OP_STX)   ? !ser_tx_full :
                          (bop == `OP_SRX)   ? (ser_rx_avail || ser_rx_end || bsto) : 1'b1;
      assign bg_met[t]  = (bop == `OP_WAIT) ? bpin : ser_rx_avail;
    end
  endgenerate

  // After a commit (or a park) the other thread goes next if ready,
  // else this one if it still runs (rule 6).
  wire thr_start = is_thread && (w_cond == `TH_START);
  wire thr_stop  = is_thread && (w_cond == `TH_STOP);
  wire oth_ready_next = thr_start ? 1'b1 : thr_stop ? 1'b0 : oth_ready;
  wire oth_run_next   = thr_start ? 1'b1 : thr_stop ? 1'b0 : run_q[oth];
  wire oth_resume     = !thr_start && park_q[oth];

  // -----------------------------------------------------------------
  // Main sequential FSM.
  // -----------------------------------------------------------------
  integer k;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      state                 <= S_LOAD;
      cur                   <= 1'b0;
      for (k = 0; k < 2; k = k + 1) begin
        pc_q[k]    <= 9'd0;
        ir_q[k]    <= 16'd0;
        flag_q[k]  <= 1'b0;
        rs0_q[k]   <= 9'd0;
        rs1_q[k]   <= 9'd0;
        rs2_q[k]   <= 9'd0;
        rs3_q[k]   <= 9'd0;
        depth_q[k] <= 3'd0;
        run_q[k]   <= 1'b0;
        park_q[k]  <= 1'b0;
        rdy_q[k]   <= 1'b0;
        met_q[k]   <= 1'b0;
        end_q[k]   <= 1'b0;
      end
      ir_lo                 <= 8'd0;
      entering_execute      <= 1'b0;
      resuming              <= 1'b0;
      illegal_op_flag       <= 1'b0;
      call_ret_misuse_flag  <= 1'b0;
      boot_addr             <= 10'd0;
      boot_full             <= 1'b0;
      load_ack              <= 1'b0;
      uo_out_reg            <= 8'd0;
      pending_lx_writeback  <= 1'b0;
      pending_lx_rd         <= 2'd0;
      pending_lx_tid        <= 1'b0;
      halted                <= 1'b0;
    end else if (!halted) begin
      // The deferred LOAD/LOADX writeback lands this cycle (rf_we).
      pending_lx_writeback <= 1'b0;

      for (k = 0; k < 2; k = k + 1)
        if (park_q[k] && !rdy_q[k] && bg_done[k]) begin
          rdy_q[k] <= 1'b1;
          met_q[k] <= bg_met[k];
          end_q[k] <= ser_rx_end;
        end

      case (state)

        S_LOAD: begin
          if (start_rise) begin
            state      <= S_FETCH_LO;
            cur        <= 1'b0;
            pc_q[0]    <= 9'd0;
            run_q[0]   <= 1'b1;
            uo_out_reg <= 8'd0;  // re-clear -- docs/architecture.md I/O reset section
          end else if (load_ack) begin
            if (host_go_fall) load_ack <= 1'b0;
          end else if (host_go_rise) begin
            boot_addr  <= boot_addr_next;
            if (boot_addr == 10'd1023) boot_full <= 1'b1;
            uo_out_reg <= boot_addr_next[7:0];
            load_ack   <= 1'b1;
          end
        end

        S_FETCH_LO: state <= S_FETCH_HI;

        S_FETCH_HI: begin
          ir_lo             <= mem_rdata;
          state             <= S_EXECUTE;
          entering_execute  <= 1'b1;
        end

        S_IDLE: begin
          // cur has stopped; wait for the other (parked) thread to be ready.
          if (oth_ready) begin
            cur <= oth;
            if (park_q[oth]) begin
              state    <= S_EXECUTE;
              resuming <= 1'b1;
            end else begin
              state    <= S_FETCH_LO;
            end
          end
        end

        S_EXECUTE: begin
          if (entering_execute) ir_q[cur] <= word;
          entering_execute <= 1'b0;

          if (exec_done) begin
            resuming <= 1'b0;
            if (resuming) begin
              park_q[cur] <= 1'b0;
              rdy_q[cur]  <= 1'b0;
            end

            if (opcode != `OP_HALT) begin
              pc_q[cur] <= next_pc;

              case (opcode)
                `OP_CMP:     flag_q[cur] <= (ra_data == rb_data);
                `OP_TESTBIT: flag_q[cur] <= ra_data[w_bitidx];
                `OP_WAIT:    flag_q[cur] <= wait_met_eff ? 1'b0 : 1'b1;
                `OP_ADD:     flag_q[cur] <= add_sum[8];
                `OP_SRX:     flag_q[cur] <= !srx_avail_eff;
                `OP_RR:      if (w_rr_fn == `RR_SUB) flag_q[cur] <= sub_diff[8];
                `OP_ALUI2:   if (w_alui_sel) flag_q[cur] <= addi_sum[8];
                `OP_CMPI:    flag_q[cur] <= w_alui_sel ? (ra_data < w_ldi_value)
                                                       : (ra_data == w_ldi_value);
                `OP_THREAD:  if (w_cond == `TH_TID) flag_q[cur] <= cur;
                default: ;
              endcase

              // Push shifts the stack down (a fifth pending address
              // drops the oldest and flags misuse); pop shifts it up,
              // the bottom entry keeping its value. An orphan RET
              // flags misuse and leaves the depth at 0.
              if (is_call) begin
                rs0_q[cur] <= pc + 9'd1;
                rs1_q[cur] <= retaddr;
                rs2_q[cur] <= ret_stk1;
                rs3_q[cur] <= ret_stk2;
                if (ret_depth == `RET_DEPTH) call_ret_misuse_flag <= 1'b1;
                else                         depth_q[cur] <= ret_depth + 3'd1;
              end else if (is_ret) begin
                rs0_q[cur] <= ret_stk1;
                rs1_q[cur] <= ret_stk2;
                rs2_q[cur] <= ret_stk3;
                if (!return_valid) call_ret_misuse_flag <= 1'b1;
                else               depth_q[cur] <= ret_depth - 3'd1;
              end

              if (opcode == `OP_LOAD || opcode == `OP_LOADX) begin
                pending_lx_writeback <= 1'b1;
                pending_lx_rd        <= w_rd;
                pending_lx_tid       <= cur;
              end

              if (opcode == `OP_OUT) uo_out_reg <= ra_data;

              if (!opcode_recognized) illegal_op_flag <= 1'b1;

              if (thr_start) begin
                pc_q[oth]    <= w_addr;
                depth_q[oth] <= 3'd0;
                run_q[oth]   <= 1'b1;
                park_q[oth]  <= 1'b0;
                rdy_q[oth]   <= 1'b0;
              end else if (thr_stop) begin
                run_q[oth]   <= 1'b0;
                park_q[oth]  <= 1'b0;
                rdy_q[oth]   <= 1'b0;
              end
            end else begin
              run_q[cur] <= 1'b0;   // HALT stops this thread only
            end

            // Next instruction slot.
            if (oth_ready_next) begin
              cur <= oth;
              if (oth_resume) begin
                state    <= S_EXECUTE;
                resuming <= 1'b1;
              end else begin
                state    <= S_FETCH_LO;
              end
            end else if (opcode != `OP_HALT) begin
              state <= S_FETCH_LO;
            end else if (oth_run_next) begin
              state <= S_IDLE;
            end else begin
              // Both threads stopped: freeze exactly here, as HALT on a
              // single-thread core (docs/isa.md HALT row) -- no further
              // state changes until reset.
              halted <= 1'b1;
            end
          end else if (park_now) begin
            park_q[cur] <= 1'b1;
            rdy_q[cur]  <= 1'b0;
            cur         <= oth;
            if (park_q[oth]) begin
              state    <= S_EXECUTE;
              resuming <= 1'b1;
            end else begin
              state    <= S_FETCH_LO;
            end
          end
        end

        default: state <= S_LOAD;
      endcase
    end
  end

  // illegal_op_flag/call_ret_misuse_flag are formal/debug-visibility
  // only (docs/isa.md Undefined opcode behavior, Branch format) -- no
  // port exposes them yet, hence no reader. start_fall is pin_ctrl.v's
  // own driver-contention gate (docs/architecture.md LOAD section),
  // not something core.v acts on.
  wire _unused = &{start_fall, illegal_op_flag, call_ret_misuse_flag, 1'b0};

endmodule
