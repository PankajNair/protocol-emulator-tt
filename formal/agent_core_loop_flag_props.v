// agent_core_loop_flag_props.v
// Formal properties targeting src/cpu/core.v's LOOP semantics and the
// shared-flag writer set -- the "LOOP never writes the flag" candidate in
// formal/README.md.
//
// Spec: docs/isa.md opcode table -- LOOP (16) "decrement Rd, branch if
// nonzero. Does not touch the shared flag"; SHIFT (8) "does not touch the
// shared flag"; CMP (17) flag = (Rd==Rs); TEST-bit (11) flag = Rd[bit];
// WAIT (10) writes flag on exit, 0 if the pin condition was met, 1 on
// timeout (condition-met wins on the expiry cycle); ADD (20) flag = carry
// out of Rd + Rs; XOR (19) "flag untouched". ISA v2 (2026-12): RR (25)
// fn word[2:0] = 2 SUB sets flag = borrow (Rs > Rd unsigned), the other
// RR functions (AND/OR/MOV/STOREX/JR, illegal 6/7) don't touch it; ALUI
// (26) ANDI/ORI don't; ALUI2 (27) imm[8]=0 XORI doesn't, imm[8]=1 ADDI
// sets flag = carry out of Rd + imm8; CMPI (28) imm[8]=0 flag =
// (Rd == imm8), imm[8]=1 CMPLTI flag = (Rd < imm8) unsigned. Branch
// format section: the flag-writers are CMP, CMPI, TEST-bit, WAIT, ADD,
// ADDI, SUB and SRX, plus THREAD TID (29, cond 10: flag = the executing
// thread's number, docs/isa.md row 29 / threads.md), and nothing else.
// (ADD and XOR added 2026-10-23, SRX 2026-11-04, SUB/ADDI/CMPI and TID
// 2026-12.)
// Formats (word = {high byte, low byte}, opcode = word[15:11]):
//   LOOP     opcode | addr(9)=word[10:2] | Rd(2)=word[1:0]
//   CMP      opcode | Rd=word[10:9] | Rs=word[8:7] | reserved
//   TEST-bit opcode | Rd=word[10:9] | imm; bit_index = word[2:0]
//   RR       opcode | Rd=word[10:9] | Rs=word[8:7] | fn=word[2:0]
//   ALUI2/CMPI opcode | Rd=word[10:9] | sel=word[8] | imm8=word[7:0]
//   WAIT     opcode | exp=word[10:9] | pin(3)=word[8:6] | level=word[5] | mant
//
// Toolchain constraint: plain immediate assertions inside
// `always @(posedge clk)` only (formal/scripts/formal_common.py).
//
// Independence: never reads core.v's `opcode`, `word`, `ir`, `ir_lo`,
// `w_*`, `loop_taken`, `loop_result`, `next_pc`, `branch_taken`,
// `entering_execute`, `exec_done`, `reg_w_*`. Internals read, and why
// they are not circular:
//   - `state`: architectural FSM named by the spec. Locates FETCH_HI
//     (mem_rdata = low byte, mem_addr = PC*2+1) and the FETCH_HI->EXECUTE
//     step (mem_rdata = high byte), as in the other core props files; it
//     is also asserted on (LOOP returns to FETCH_LO in one cycle).
//   - `rf_we`/`rf_waddr`/`rf_wdata`: the regfile's literal write-port
//     inputs. They build a ghost copy of R0-R3 (g_rf). The ghost is
//     itself cross-checked every cycle against BOTH read ports
//     (ra_data == g_rf[reg_a_sel], rb_data == g_rf[reg_b_sel]), so it
//     cannot drift from the real regfile unnoticed. At a LOOP commit the
//     write port is the OBJECT of the counter assert.
//   - `reg_a_sel`/`reg_b_sel`: only select which ghost entry the read-port
//     consistency check compares against. The LOOP / CMP / TEST-bit
//     reference values use g_rf indexed by the register field decoded
//     from mem_rdata -- never by the core's own mux choice. The core's
//     LOOP mux choice is separately asserted (reg_a_sel == field).
//   - `flag`: asserted on; its own previous value is the frame reference.
//   - `pin_read` (free input), `pc`, `mem_addr`: port/asserted only.
//
// Environment: the one assume is "reset at step 0". rst_n and all other
// inputs are free afterwards (mid-trace resets explored).
// Scope: bounded BMC at the default depth 20.

module core_loop_flag_props (
    input wire        clk,
    input wire        rst_n,
    input wire        exec_commit,      // DEBUG_PORTS (two-thread core: TSTART assume only)
    input wire        thr_start,        // DEBUG_PORTS (two-thread core: TSTART assume only)
    input wire        cur,              // DEBUG_PORTS (invariant; TID expected flag)
    input wire        resuming,         // DEBUG_PORTS (two-thread core: invariant only)
    input wire        pending_lx_tid,   // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  run_q,            // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  park_q,           // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  rdy_q,            // DEBUG_PORTS (two-thread core: invariant only)
    input wire [9:0]  mem_addr,
    input wire [7:0]  mem_rdata,
    input wire        pin_read,
    input wire        ser_rx_avail,
    input wire [2:0]  state,       // DEBUG_PORTS
    input wire [8:0]  pc,          // DEBUG_PORTS
    input wire        flag,        // DEBUG_PORTS
    input wire        rf_we,       // DEBUG_PORTS
    input wire [1:0]  rf_waddr,    // DEBUG_PORTS
    input wire [7:0]  rf_wdata,    // DEBUG_PORTS
    input wire [1:0]  reg_a_sel,   // DEBUG_PORTS
    input wire [1:0]  reg_b_sel,   // DEBUG_PORTS
    input wire [7:0]  ra_data,     // DEBUG_PORTS
    input wire [7:0]  rb_data,     // DEBUG_PORTS
    // k-induction auxiliary-invariant observation only (asserted on,
    // never used to identify an instruction):
    input wire        halted,           // DEBUG_PORTS
    input wire [15:0] ir,               // DEBUG_PORTS
    input wire [7:0]  ir_lo,            // DEBUG_PORTS
    input wire        entering_execute, // DEBUG_PORTS
    input wire [31:0] rf_regs           // DEBUG_PORTS (child u_regfile.regs, {R3,R2,R1,R0})
);

  localparam S_FETCH_LO = 2'd1;
  localparam S_FETCH_HI = 2'd2;
  localparam S_EXECUTE  = 2'd3;

  // docs/isa.md opcode table.
  localparam OP_BRANCH  = 5'd3;
  localparam OP_LDI     = 5'd4;
  localparam OP_SHIFT   = 5'd8;
  localparam OP_WAIT    = 5'd10;
  localparam OP_TESTBIT = 5'd11;
  localparam OP_LOOP    = 5'd16;
  localparam OP_CMP     = 5'd17;
  localparam OP_XOR     = 5'd19;
  localparam OP_ADD     = 5'd20;
  localparam OP_SRX     = 5'd23;
  localparam OP_RR      = 5'd25;
  localparam OP_ALUI    = 5'd26;
  localparam OP_ALUI2   = 5'd27;
  localparam OP_CMPI    = 5'd28;

  // ======================================================================
  // Environment: genuine reset at step 0 (async reset). Free after.
  // ======================================================================
  initial assume (!rst_n);
  // Two-hardware-thread core (docs/threads.md): this file states
  // single-thread behaviour, so thread 1 never runs -- the THREAD
  // opcode's TSTART never commits. A program that never executes
  // THREAD behaves exactly as on a single-thread core (threads.md);
  // the threaded behaviour itself is agent_core_threads_props.v's.
  always @(*) assume (!(rst_n && exec_commit && thr_start));
  // Auxiliary invariant for k-induction (asserted, so itself proven):
  // under that assume thread 1 never runs, so the core never parks,
  // idles, resumes or switches threads, and every register write --
  // the deferred LOAD/LOADX one included -- is thread 0's.
  always @(posedge clk) begin
    if (rst_n) begin
      cover (run_q[0]);
      assert (run_q[1] == 1'b0);
      assert (cur == 1'b0);
      assert (park_q == 2'b00);
      assert (rdy_q == 2'b00);
      assert (!resuming);
      assert (!pending_lx_tid);
      assert (state != 3'd4);
    end
  end

  // ----------------------------------------------------------------------
  // Commit identification (port level).
  // ----------------------------------------------------------------------
  reg       p_valid;
  reg [1:0] p_state;
  reg [7:0] g_lo;        // low byte, mem_rdata during FETCH_HI
  reg [8:0] g_fpc;       // mem_addr[9:1] during FETCH_HI
  reg [4:0] cur_op_r;    // opcode of the EXECUTE in progress (after 1st cycle)
  reg       cur_lvl_r;   // WAIT level bit of the EXECUTE in progress

  wire        entering = rst_n && p_valid && (p_state == S_FETCH_HI) && (state == S_EXECUTE);
  wire [15:0] g_word   = {mem_rdata, g_lo};
  wire [4:0]  g_op     = g_word[15:11];
  wire [8:0]  g_addr   = g_word[10:2];
  wire [1:0]  g_lrd    = g_word[1:0];     // LOOP counter register
  wire [1:0]  g_rd     = g_word[10:9];    // CMP / TEST-bit Rd
  wire [1:0]  g_rs     = g_word[8:7];     // CMP Rs
  wire [2:0]  g_bit    = g_word[2:0];     // TEST-bit index
  wire [2:0]  g_fn     = g_word[2:0];     // RR function
  wire        g_sel    = g_word[8];       // ALUI2/CMPI imm[8]
  wire [7:0]  g_imm8   = g_word[7:0];

  wire [4:0]  cur_op   = entering ? g_op : cur_op_r;
  wire        cur_lvl  = entering ? g_lo[5] : cur_lvl_r;
  wire        in_exec  = rst_n && (state == S_EXECUTE);
  // RR/ALUI2/CMPI are single-cycle: their writer status is decided on the
  // entering cycle from the fields in mem_rdata.
  wire        is_writer = (cur_op == OP_CMP) || (cur_op == OP_TESTBIT) || (cur_op == OP_WAIT) ||
                          (cur_op == OP_ADD) || (cur_op == OP_SRX) ||
                          (entering && g_op == OP_RR && g_fn == 3'd2) ||
                          (entering && g_op == OP_ALUI2 && g_sel) ||
                          (entering && g_op == OP_CMPI) ||
                          (entering && g_op == 5'd29 && g_word[1:0] == 2'b10);

  // ----------------------------------------------------------------------
  // Ghost regfile, built from the regfile's write port (reset 0).
  // ----------------------------------------------------------------------
  reg [7:0] g_rf [0:3];

  wire [7:0] old_lp   = g_rf[g_lrd];
  wire [7:0] dec_lp   = old_lp - 8'd1;
  wire       c_loop   = entering && (g_op == OP_LOOP);
  wire       c_cmp    = entering && (g_op == OP_CMP);
  wire       c_test   = entering && (g_op == OP_TESTBIT);
  wire       c_shift  = entering && (g_op == OP_SHIFT);
  wire       c_add    = entering && (g_op == OP_ADD);
  wire       c_xor    = entering && (g_op == OP_XOR);
  wire [8:0] add_full = {1'b0, g_rf[g_rd]} + {1'b0, g_rf[g_rs]};
  wire       c_rr     = entering && (g_op == OP_RR);
  wire       c_sub    = c_rr && (g_fn == 3'd2);
  wire       c_alui   = entering && (g_op == OP_ALUI);
  wire       c_alui2  = entering && (g_op == OP_ALUI2);
  wire       c_addi   = c_alui2 && g_sel;
  wire       c_cmpi   = entering && (g_op == OP_CMPI);
  wire [8:0] addi_full = {1'b0, g_rf[g_rd]} + {1'b0, g_imm8};
  wire       c_tid    = entering && (g_op == 5'd29) && (g_word[1:0] == 2'b10);

  // Previous-cycle snapshots.
  reg       p_flag, p_exec, p_writer, p_loop, p_cmp, p_test, p_shift, p_wait, p_lvl, p_pin;
  reg       p_srx, p_avail;
  reg [4:0] p_op;
  reg [7:0] p_old;
  reg [8:0] p_target, p_fpc;
  reg       p_exp_flag;   // expected flag after a CMP / TEST-bit commit
  reg       p_add, p_xor;
  reg       p_carry;      // expected flag after an ADD commit (carry out)
  reg       p_cmp_same;   // CMP had Rd == Rs (field-wise)
  reg       p_rr, p_alui, p_alui2, p_sub, p_addi, p_cmpi, p_sel;
  reg [2:0] p_fn;
  reg       p_borrow;     // expected flag after SUB: Rs > Rd unsigned
  reg       p_icarry;     // expected flag after ADDI: carry out of Rd + imm8
  reg       p_cmpi_flag;  // expected flag after CMPI/CMPLTI
  reg       p_cmpi_alt;   // the other CMPI variant's value (cover only)
  reg       p_tid, p_tcur; // TID commit; the executing thread's number

  integer i;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      p_valid    <= 1'b0;
      p_state    <= 2'd0;
      g_lo       <= 8'd0;
      g_fpc      <= 9'd0;
      cur_op_r   <= 5'd0;
      cur_lvl_r  <= 1'b0;
      for (i = 0; i < 4; i = i + 1) g_rf[i] <= 8'd0;
      p_flag     <= 1'b0;
      p_exec     <= 1'b0;
      p_writer   <= 1'b0;
      p_loop     <= 1'b0;
      p_cmp      <= 1'b0;
      p_test     <= 1'b0;
      p_shift    <= 1'b0;
      p_wait     <= 1'b0;
      p_srx      <= 1'b0;
      p_avail    <= 1'b0;
      p_lvl      <= 1'b0;
      p_pin      <= 1'b0;
      p_op       <= 5'd0;
      p_old      <= 8'd0;
      p_target   <= 9'd0;
      p_fpc      <= 9'd0;
      p_exp_flag <= 1'b0;
      p_add      <= 1'b0;
      p_xor      <= 1'b0;
      p_carry    <= 1'b0;
      p_cmp_same <= 1'b0;
      p_rr       <= 1'b0;
      p_alui     <= 1'b0;
      p_alui2    <= 1'b0;
      p_sub      <= 1'b0;
      p_addi     <= 1'b0;
      p_cmpi     <= 1'b0;
      p_sel      <= 1'b0;
      p_fn       <= 3'd0;
      p_borrow   <= 1'b0;
      p_icarry   <= 1'b0;
      p_cmpi_flag <= 1'b0;
      p_cmpi_alt <= 1'b0;
      p_tid      <= 1'b0;
      p_tcur     <= 1'b0;
    end else begin
      p_valid <= 1'b1;
      p_state <= state;
      if (state == S_FETCH_HI) begin
        g_lo  <= mem_rdata;
        g_fpc <= mem_addr[9:1];
      end
      cur_op_r  <= cur_op;
      cur_lvl_r <= cur_lvl;
      if (rf_we) g_rf[rf_waddr] <= rf_wdata;
      p_flag     <= flag;
      p_exec     <= in_exec;
      p_writer   <= in_exec && is_writer;
      p_op       <= cur_op;
      p_loop     <= c_loop;
      p_cmp      <= c_cmp;
      p_test     <= c_test;
      p_shift    <= c_shift;
      p_wait     <= in_exec && (cur_op == OP_WAIT);
      p_srx      <= in_exec && (cur_op == OP_SRX);
      p_avail    <= ser_rx_avail;
      p_lvl      <= cur_lvl;
      p_pin      <= pin_read;
      p_old      <= old_lp;
      p_target   <= (dec_lp != 8'd0) ? g_addr : (g_fpc + 9'd1);
      p_fpc      <= g_fpc;
      p_exp_flag <= c_cmp ? (g_rf[g_rd] == g_rf[g_rs]) : g_rf[g_rd][g_bit];
      p_cmp_same <= (g_rd == g_rs);
      p_add      <= c_add;
      p_xor      <= c_xor;
      p_carry    <= add_full[8];
      p_rr       <= c_rr;
      p_alui     <= c_alui;
      p_alui2    <= c_alui2;
      p_sub      <= c_sub;
      p_addi     <= c_addi;
      p_cmpi     <= c_cmpi;
      p_sel      <= g_sel;
      p_fn       <= g_fn;
      p_borrow   <= (g_rf[g_rs] > g_rf[g_rd]);
      p_icarry   <= addi_full[8];
      p_cmpi_flag <= g_sel ? (g_rf[g_rd] < g_imm8) : (g_rf[g_rd] == g_imm8);
      p_cmpi_alt  <= g_sel ? (g_rf[g_rd] == g_imm8) : (g_rf[g_rd] < g_imm8);
      p_tid       <= c_tid;
      p_tcur      <= cur;
    end
  end

  wire chk = rst_n && p_valid;

  // ======================================================================
  // Property 0 -- ghost regfile tracks the real one (both read ports).
  // ======================================================================
  always @(posedge clk) begin
    if (rst_n) begin
      cover (in_exec && ra_data != 8'd0);
      assert (ra_data == g_rf[reg_a_sel]);
      assert (rb_data == g_rf[reg_b_sel]);
    end
  end

  // ======================================================================
  // Property 1 -- frame: the flag can only change on the cycle after an
  // EXECUTE cycle of a named writer (CMP, CMPI/CMPLTI, TEST-bit, WAIT,
  // ADD, ADDI, SUB, SRX). Every other commit (LOOP, SHIFT, BRANCH, XOR,
  // RR AND/OR/MOV/STOREX/JR/6/7, ANDI/ORI, XORI, reserved, ...) and
  // every non-EXECUTE cycle holds it.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && !p_writer) begin
      cover (p_loop  && !p_flag);
      cover (p_loop  &&  p_flag);
      cover (p_shift && !p_flag);
      cover (p_shift &&  p_flag);
      cover (p_exec && p_op == OP_BRANCH &&  p_flag);
      cover (p_exec && p_op >= 5'd25     &&  p_flag);
      cover (p_exec && p_op == 5'd22     &&  p_flag);   // STX
      cover (p_xor  &&  p_flag);
      cover (p_xor  && !p_flag);
      cover (p_exec && p_op >= 5'd29     &&  p_flag);
      cover (p_rr && p_fn == 3'd0 &&  p_flag);   // AND
      cover (p_rr && p_fn == 3'd1 && !p_flag);   // OR
      cover (p_rr && p_fn == 3'd3 &&  p_flag);   // MOV
      cover (p_rr && p_fn == 3'd4 &&  p_flag);   // STOREX
      cover (p_rr && p_fn == 3'd5 &&  p_flag);   // JR
      cover (p_rr && p_fn[2:1] == 2'b11 && p_flag);  // illegal fn 6/7
      cover (p_alui  && !p_sel &&  p_flag);      // ANDI
      cover (p_alui  &&  p_sel &&  p_flag);      // ORI
      cover (p_alui2 && !p_sel &&  p_flag);      // XORI
      cover (p_alui2 && !p_sel && !p_flag);
      assert (flag == p_flag);
    end
  end

  // ======================================================================
  // Property 2 -- LOOP counter: writes its own register (low 2 bits of
  // the word) with old-1 mod 256, in its single EXECUTE cycle, reading
  // the old value through read port A.
  // ======================================================================
  always @(posedge clk) begin
    if (c_loop) begin
      cover (old_lp == 8'd0);
      cover (old_lp == 8'd1);
      cover (old_lp >  8'd1 && g_lrd != 2'd0);
      assert (reg_a_sel == g_lrd);
      assert (ra_data == old_lp);
      assert (rf_we);
      assert (rf_waddr == g_lrd);
      assert (rf_wdata == dec_lp);
    end
  end

  // ======================================================================
  // Property 3 -- LOOP branch: next fetch at addr if old-1 != 0, else at
  // PC+1. One EXECUTE cycle.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_loop) begin
      cover (p_old == 8'd1 && p_target != p_fpc + 9'd1 + 9'd1);    // falls through
      cover (p_old >  8'd1 && p_target != p_fpc + 9'd1);           // taken
      cover (p_old == 8'd0 && p_target != p_fpc + 9'd1);           // wrap: taken
      cover (p_old == 8'd0 && p_target != p_fpc + 9'd1 && !p_flag);
      cover (p_old == 8'd1 && p_flag);
      assert (state == S_FETCH_LO);
      assert (pc == p_target);
      assert (mem_addr == {p_target, 1'b0});
    end
  end

  // ======================================================================
  // Property 4 -- the named writers do write. CMP: flag = (Rd == Rs);
  // TEST-bit: flag = Rd[bit]; WAIT (on its exit cycle): flag = !(pin ==
  // level), i.e. 0 if met, 1 on timeout. Reference values come from the
  // ghost regfile indexed by the fields in mem_rdata.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_cmp) begin
      cover (!p_cmp_same &&  p_exp_flag);
      cover (!p_cmp_same && !p_exp_flag &&  p_flag);
      cover (!p_cmp_same &&  p_exp_flag && !p_flag);
      assert (flag == p_exp_flag);
    end
    if (chk && p_test) begin
      cover ( p_exp_flag && !p_flag);
      cover (!p_exp_flag &&  p_flag);
      assert (flag == p_exp_flag);
    end
    // ADD: flag = carry out of Rd + Rs, both directions of change
    if (chk && p_add) begin
      cover ( p_carry && !p_flag);
      cover (!p_carry &&  p_flag);
      assert (flag == p_carry);
    end
    // SRX (on its exit cycle): flag = 0 with a byte, 1 on an end of
    // packet or a timeout (docs/serial_engine.md; parent edit 2026-11-04)
    if (chk && p_srx && state == S_FETCH_LO) begin
      cover ( p_avail &&  p_flag);
      cover (!p_avail && !p_flag);
      assert (flag == !p_avail);
    end
    // SUB (RR fn 2): flag = borrow, 1 iff Rs > Rd unsigned
    if (chk && p_sub) begin
      cover ( p_borrow && !p_flag);
      cover (!p_borrow &&  p_flag);
      assert (flag == p_borrow);
    end
    // ADDI (ALUI2 imm[8]=1): flag = carry out of Rd + imm8
    if (chk && p_addi) begin
      cover ( p_icarry && !p_flag);
      cover (!p_icarry &&  p_flag);
      assert (flag == p_icarry);
    end
    // CMPI (imm[8]=0): flag = (Rd == imm8); CMPLTI (imm[8]=1): flag =
    // (Rd < imm8) unsigned. Covers where the two variants disagree.
    if (chk && p_cmpi) begin
      cover (!p_sel &&  p_cmpi_flag && !p_flag);
      cover (!p_sel && !p_cmpi_flag &&  p_cmpi_alt &&  p_flag);
      cover ( p_sel &&  p_cmpi_flag && !p_flag);
      cover ( p_sel && !p_cmpi_flag &&  p_cmpi_alt &&  p_flag);
      assert (flag == p_cmpi_flag);
    end
    // TID (THREAD cond 10): flag = the executing thread's number
    if (chk && p_tid) begin
      cover (p_flag != p_tcur);
      assert (flag == p_tcur);
    end
    if (chk && p_wait && state == S_FETCH_LO) begin
      cover (p_pin == p_lvl &&  p_flag);
      cover (p_pin != p_lvl && !p_flag);
      assert (flag == (p_pin != p_lvl));
    end
  end

  // ======================================================================
  // Auxiliary invariants for k-induction (make prove). Each links ghost
  // state to the core's real state; every one is itself proven. They are
  // what rules out the unreachable induction start states (ghost regfile
  // entry that disagrees with an unread real register, a stale cur_op_r /
  // cur_lvl_r vs the latched instruction word, ...).
  // ======================================================================
  always @(posedge clk) begin
    if (rst_n) begin
      cover (in_exec && !entering && cur_op_r == OP_WAIT);
      // Ghost regfile == real regfile, all four entries (not just the two
      // the read ports happen to select).
      assert (rf_regs == {g_rf[3], g_rf[2], g_rf[1], g_rf[0]});
      // g_lo and core's ir_lo both capture mem_rdata in FETCH_HI.
      assert (ir_lo == g_lo);
      // HALT only freezes in EXECUTE, after clearing entering_execute.
      assert (!halted || state == S_EXECUTE);
      assert (!halted || !entering_execute);
      assert (!entering_execute || state == S_EXECUTE);
      // First cycle after reset is LOAD.
      assert (p_valid || state == 2'd0);
    end
    if (chk && state == S_EXECUTE) begin
      cover (entering_execute);
      // core's first-EXECUTE-cycle marker == checker's FETCH_HI->EXECUTE step.
      assert (entering_execute == (p_state == S_FETCH_HI));
      // PC is the address fetched in FETCH_HI for the whole EXECUTE.
      assert (pc == g_fpc);
    end
    if (in_exec && !entering) begin
      cover (cur_op_r == OP_WAIT && cur_lvl_r);
      // Latched word's opcode / WAIT level == the checker's own copy.
      assert (ir[15:11] == cur_op_r);
      assert (ir[5] == cur_lvl_r);
    end
  end

endmodule

bind protocol_cpu_core core_loop_flag_props u_core_loop_flag_props (
    .clk      (clk),
    .exec_commit(exec_commit),
    .thr_start(thr_start),
    .cur(cur),
    .resuming(resuming),
    .pending_lx_tid(pending_lx_tid),
    .run_q(run_q),
    .park_q(park_q),
    .rdy_q(rdy_q),
    .rst_n    (rst_n),
    .mem_addr (mem_addr),
    .mem_rdata(mem_rdata),
    .pin_read (pin_read),
    .ser_rx_avail(ser_rx_avail),
    .state    (state),
    .pc       (pc),
    .flag     (flag),
    .rf_we    (rf_we),
    .rf_waddr (rf_waddr),
    .rf_wdata (rf_wdata),
    .reg_a_sel(reg_a_sel),
    .reg_b_sel(reg_b_sel),
    .ra_data  (ra_data),
    .rb_data  (rb_data),
    .halted   (halted),
    .ir       (ir),
    .ir_lo    (ir_lo),
    .entering_execute(entering_execute),
    .rf_regs  (u_regfile.regs)
);
