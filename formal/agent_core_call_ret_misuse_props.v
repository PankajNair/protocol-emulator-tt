// agent_core_call_ret_misuse_props.v
// Formal properties targeting src/cpu/core.v's CALL/RET return stack and
// misuse diagnosability -- the "CALL/RET misuse-flag soundness/
// completeness" candidate in formal/README.md, revised for ISA v2.
//
// Spec: docs/isa.md "Instruction formats" (opcode = word[15:11], fields
// MSB-first; low byte fetched in FETCH_LO at PC*2, high byte in FETCH_HI
// at PC*2+1), "Branch format -- opcode(5) | addr(9) | cond(2)" (so
// addr = word[10:2], cond = word[1:0]; cond 11 = CALL), opcode table
// (RET = 2, BRANCH = 3), "CALL/RET: a 4-entry return stack" (ISA v2):
//   - CALL pushes its own address + 1 and jumps; push shifts every entry
//     down one place; a fifth pending CALL drops the bottom entry.
//   - RET jumps to the top entry and pops; pop shifts every entry up one
//     place, the bottom entry keeping its value.
//   - Reset: all four entries 0, nothing pending.
// and "Return-stack misuse is diagnosable": the stack counts its pending
// entries (0-4); the sticky misuse flag (reset-only clear) is set by a
// CALL with four already pending (count stays 4) or a RET with none
// pending (an orphan RET -- still jumps to the stale top, count stays 0).
// return_valid is "count != 0".
//
// Toolchain constraint: plain immediate assertions inside
// `always @(posedge clk)` only (formal/scripts/formal_common.py).
//
// Independence: never reads core.v's `opcode`, `word`, `ir`, `ir_lo`,
// `w_cond`, `w_addr`, `is_call`, `is_ret`, `branch_taken`, `next_pc`,
// `entering_execute` or `exec_done`. The committing instruction is
// rebuilt at port level, as in agent_core_illegal_opcode_props.v:
//   - `state` (DEBUG_PORTS): used ONLY to locate FETCH_HI (mem_rdata =
//     low byte, mem_addr = PC*2+1) and the FETCH_HI->EXECUTE step
//     (mem_rdata = high byte). Architectural FSM named by the spec, not
//     decode; it is also asserted on (back to FETCH_LO after the commit).
//   - `mem_rdata` (free input): word = {high, low}; opcode/addr/cond from
//     the spec's bit positions.
//   - `mem_addr[9:1]` during FETCH_HI: the instruction's own word address.
// The ghost stack (g_ra = top, g_s1..g_s3 below it) and ghost count g_d
// are built only from those identified commits. `return_valid`,
// `retaddr`, `ret_stk1-3`, `ret_depth`, `pc`, `halted` are only ever the
// OBJECT of asserts. The only antecedent use of `call_ret_misuse_flag`
// is its own previous value in the soundness/stickiness checks on that
// same flag (a rise / a hold of the object itself).
//
// Environment: the one assume is "reset at step 0". rst_n, start_rise
// and mem_rdata are otherwise free (mid-trace resets explored).
// Scope: BMC at the default depth 20 plus k-induction (make prove). The
// deepest covers (fifth pending CALL; a pop with all four entries
// non-zero) need five commits, the fifth at step 16. One cover is [deep]
// (orphan RET to a stale non-zero top, nine commits):
// deep-evidence: test_call_ret_fifth_call_overflows

module core_call_ret_misuse_props (
    input wire        clk,
    input wire        rst_n,
    input wire        exec_commit,      // DEBUG_PORTS (two-thread core: TSTART assume only)
    input wire        thr_start,        // DEBUG_PORTS (two-thread core: TSTART assume only)
    input wire        cur,              // DEBUG_PORTS (two-thread core: invariant only)
    input wire        resuming,         // DEBUG_PORTS (two-thread core: invariant only)
    input wire        pending_lx_tid,   // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  run_q,            // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  park_q,           // DEBUG_PORTS (two-thread core: invariant only)
    input wire [1:0]  rdy_q,            // DEBUG_PORTS (two-thread core: invariant only)
    input wire [9:0]  mem_addr,
    input wire [7:0]  mem_rdata,
    input wire [2:0]  state,                 // DEBUG_PORTS
    input wire [8:0]  pc,                    // DEBUG_PORTS
    input wire        return_valid,          // DEBUG_PORTS
    input wire [8:0]  retaddr,               // DEBUG_PORTS
    input wire [8:0]  ret_stk1,              // DEBUG_PORTS
    input wire [8:0]  ret_stk2,              // DEBUG_PORTS
    input wire [8:0]  ret_stk3,              // DEBUG_PORTS
    input wire [2:0]  ret_depth,             // DEBUG_PORTS
    input wire        call_ret_misuse_flag,  // DEBUG_PORTS
    input wire        halted                 // DEBUG_PORTS
);

  // FSM encoding per docs/architecture.md's state order.
  localparam S_FETCH_LO = 2'd1;
  localparam S_FETCH_HI = 2'd2;
  localparam S_EXECUTE  = 2'd3;

  // docs/isa.md opcode table / Branch format cond table.
  localparam OP_RET    = 5'd2;
  localparam OP_BRANCH = 5'd3;
  localparam COND_CALL = 2'b11;
  localparam DEPTH     = 3'd4;   // "4-entry return stack"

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

  wire        entering = rst_n && p_valid && (p_state == S_FETCH_HI) && (state == S_EXECUTE);
  wire [15:0] g_word   = {mem_rdata, g_lo};
  wire [4:0]  g_op     = g_word[15:11];
  wire [8:0]  g_addr   = g_word[10:2];
  wire [1:0]  g_cond   = g_word[1:0];
  wire        c_call   = entering && (g_op == OP_BRANCH) && (g_cond == COND_CALL);
  wire        c_ret    = entering && (g_op == OP_RET);

  // ----------------------------------------------------------------------
  // Ghost return stack, from identified commits only.
  // ----------------------------------------------------------------------
  reg [8:0] g_ra;        // top entry (the return-address register)
  reg [8:0] g_s1, g_s2, g_s3;
  reg [2:0] g_d;         // pending count 0-4

  wire mis_call = c_call && (g_d == DEPTH);   // fifth pending CALL
  wire mis_ret  = c_ret  && (g_d == 3'd0);    // orphan RET

  // Previous-cycle snapshots.
  reg       p_call, p_ret, p_mis_call, p_mis_ret, p_crm;
  reg [8:0] p_target, p_fpc, p_ra_before, p_s1_before, p_s2_before, p_s3_before;
  reg [2:0] p_d_before;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      p_valid     <= 1'b0;
      p_state     <= 2'd0;
      g_lo        <= 8'd0;
      g_fpc       <= 9'd0;
      g_ra        <= 9'd0;
      g_s1        <= 9'd0;
      g_s2        <= 9'd0;
      g_s3        <= 9'd0;
      g_d         <= 3'd0;
      p_call      <= 1'b0;
      p_ret       <= 1'b0;
      p_mis_call  <= 1'b0;
      p_mis_ret   <= 1'b0;
      p_crm       <= 1'b0;
      p_target    <= 9'd0;
      p_fpc       <= 9'd0;
      p_ra_before <= 9'd0;
      p_s1_before <= 9'd0;
      p_s2_before <= 9'd0;
      p_s3_before <= 9'd0;
      p_d_before  <= 3'd0;
    end else begin
      p_valid <= 1'b1;
      p_state <= state;
      if (state == S_FETCH_HI) begin
        g_lo  <= mem_rdata;
        g_fpc <= mem_addr[9:1];
      end
      if (c_call) begin
        g_ra <= g_fpc + 9'd1;
        g_s1 <= g_ra;
        g_s2 <= g_s1;
        g_s3 <= g_s2;
        if (g_d != DEPTH) g_d <= g_d + 3'd1;
      end else if (c_ret) begin
        g_ra <= g_s1;
        g_s1 <= g_s2;
        g_s2 <= g_s3;
        if (g_d != 3'd0) g_d <= g_d - 3'd1;
      end
      p_call      <= c_call;
      p_ret       <= c_ret;
      p_mis_call  <= mis_call;
      p_mis_ret   <= mis_ret;
      p_crm       <= call_ret_misuse_flag;
      p_target    <= g_addr;
      p_fpc       <= g_fpc;
      p_ra_before <= g_ra;
      p_s1_before <= g_s1;
      p_s2_before <= g_s2;
      p_s3_before <= g_s3;
      p_d_before  <= g_d;
    end
  end

  wire chk   = rst_n && p_valid;
  wire p_mis = p_mis_call || p_mis_ret;

  // ======================================================================
  // Property 1 -- the DUT's stack (all four entries), its count and
  // return_valid (= count != 0) match the ghost built from commits.
  // ======================================================================
  always @(posedge clk) begin
    if (rst_n) begin
      cover (g_d == 3'd1);
      cover (g_d == DEPTH);
      cover (p_valid && g_d == 3'd0 && p_ret);   // emptied by a RET
      assert (return_valid == (g_d != 3'd0));
      assert (retaddr == g_ra);
      assert (ret_stk1 == g_s1);
      assert (ret_stk2 == g_s2);
      assert (ret_stk3 == g_s3);
      assert (ret_depth == g_d);
      assert (g_d <= DEPTH);
    end
  end

  // ======================================================================
  // Property 2 -- soundness: the flag rises only on the cycle right after
  // a misusing commit.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && !p_crm && call_ret_misuse_flag) begin
      cover (1'b1);
      assert (p_mis);
    end
  end

  // ======================================================================
  // Property 3 -- completeness: every misusing commit sets the flag,
  // visible the next cycle. Separate covers per kind.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_mis) begin
      cover (p_mis_call);
      cover (p_mis_ret);
      cover (p_mis_call && !p_crm);   // fifth pending CALL is the FIRST misuse
      cover (p_mis_ret  && !p_crm);   // orphan RET is the FIRST misuse
      assert (call_ret_misuse_flag);
    end
  end

  // ======================================================================
  // Property 4 -- stickiness + reset value (all entries 0, nothing
  // pending, flag clear).
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_crm) begin
      cover (1'b1);
      cover (!p_mis);                  // held across a non-misusing cycle
      assert (call_ret_misuse_flag);
    end
    if (rst_n && !p_valid) begin
      cover (1'b1);
      assert (!call_ret_misuse_flag);
      assert (!return_valid);
      assert (retaddr == 9'd0);
      assert (ret_stk1 == 9'd0);
      assert (ret_stk2 == 9'd0);
      assert (ret_stk3 == 9'd0);
      assert (ret_depth == 3'd0);
    end
  end

  // ======================================================================
  // Property 5 -- control flow and stack motion, against the previous
  // cycle's ghost values. CALL: one EXECUTE cycle, next fetch at its
  // target, top = own PC+1, entries shifted down (bottom dropped), count
  // +1 saturating at 4. RET: next fetch at the old top (incl. an orphan
  // RET's stale value), entries shifted up with the bottom kept, count -1
  // saturating at 0. A correct CALL/RET leaves the flag untouched.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_call) begin
      cover (1'b1);
      cover (p_target != p_fpc + 9'd1);
      cover (p_d_before == 3'd3);                       // fills the stack
      cover (p_d_before == DEPTH && p_s3_before != 9'd0); // drops a real entry
      assert (state == S_FETCH_LO);
      assert (!halted);
      assert (pc == p_target);
      assert (mem_addr == {p_target, 1'b0});
      assert (retaddr == p_fpc + 9'd1);
      assert (return_valid);
      assert (ret_stk1 == p_ra_before);
      assert (ret_stk2 == p_s1_before);
      assert (ret_stk3 == p_s2_before);
      assert (ret_depth == ((p_d_before == DEPTH) ? DEPTH : p_d_before + 3'd1));
    end
    if (chk && p_ret) begin
      cover (1'b1);
      // [deep] -- a non-zero top at count 0 needs four CALLs (so a value
      // reaches the bottom entry), four RETs, then the orphan RET: nine
      // commits, step 28 > depth 20. Driven in simulation by
      // test_call_ret_fifth_call_overflows (its last RET); the asserts are
      // proven for all states by k-induction.
      cover (p_mis_ret && p_ra_before != 9'd0);  // [deep] orphan RET, stale non-zero top
      cover (p_mis_ret && p_ra_before == 9'd0);  // orphan RET straight after reset
      cover (p_d_before == 3'd2 && p_ra_before != p_s1_before);  // nested return
      cover (p_d_before == DEPTH && p_s3_before != 9'd0 && p_s3_before != p_s2_before);  // bottom kept
      assert (state == S_FETCH_LO);
      assert (!halted);
      assert (pc == p_ra_before);
      assert (mem_addr == {p_ra_before, 1'b0});
      assert (retaddr == p_s1_before);
      assert (ret_stk1 == p_s2_before);
      assert (ret_stk2 == p_s3_before);
      assert (ret_stk3 == p_s3_before);
      assert (ret_depth == ((p_d_before == 3'd0) ? 3'd0 : p_d_before - 3'd1));
      assert (return_valid == (p_d_before > 3'd1));
    end
    // Correct usage is not misuse.
    if (chk && (p_call || p_ret) && !p_mis) begin
      cover (p_call);
      cover (p_ret && p_d_before != 3'd0 && !p_crm);   // matched CALL...RET, clean flag
      cover (p_call && p_d_before == 3'd3 && !p_crm);  // fourth nested CALL, clean flag
      assert (call_ret_misuse_flag == p_crm);
    end
  end

endmodule

bind protocol_cpu_core core_call_ret_misuse_props u_core_call_ret_misuse_props (
    .clk                 (clk),
    .exec_commit(exec_commit),
    .thr_start(thr_start),
    .cur(cur),
    .resuming(resuming),
    .pending_lx_tid(pending_lx_tid),
    .run_q(run_q),
    .park_q(park_q),
    .rdy_q(rdy_q),
    .rst_n               (rst_n),
    .mem_addr            (mem_addr),
    .mem_rdata           (mem_rdata),
    .state               (state),
    .pc                  (pc),
    .return_valid        (return_valid),
    .retaddr             (retaddr),
    .ret_stk1            (ret_stk1),
    .ret_stk2            (ret_stk2),
    .ret_stk3            (ret_stk3),
    .ret_depth           (ret_depth),
    .call_ret_misuse_flag(call_ret_misuse_flag),
    .halted              (halted)
);
