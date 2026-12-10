// agent_core_illegal_opcode_props.v
// Formal properties targeting src/cpu/core.v's illegal-opcode detection
// -- the "illegal-opcode detection" candidate in formal/README.md.
//
// Spec: docs/isa.md "Undefined opcode behavior" + opcode table rows
// `25`, `29` and `30-31` (ISA v2, threads 2026-12): the illegal set is
// opcodes 30-31, RR (25) function codes 6 and 7 (function = word[2:0],
// Reg-reg format) and THREAD (29) cond 11 (cond = word[1:0], branch
// format); TSTART/TSTOP/TID (29, cond 00/01/10) are legal.
// They execute as NOP and set a sticky flag, cleared only by reset
// ("Reset value: all registers 0"); every other encoding -- the v2
// opcodes 25 (fn 0-5), 26, 27, 28 included -- leaves the flag alone. And
// docs/architecture.md "FETCH_LO / FETCH_HI / EXECUTE" (FETCH_HI issues
// the high-byte read at PC*2+1, the SRAM has 1-cycle read latency, so
// EXECUTE's first cycle sees the high byte -- opcode = word[15:11] =
// high_byte[7:3] -- on mem_rdata; NOP is "uniform 3 cycles", i.e. one
// EXECUTE cycle, then back to FETCH_LO).
//
// Toolchain constraint: plain immediate assertions inside
// `always @(posedge clk)` only -- no concurrent SVA under this yosys
// build (formal/scripts/formal_common.py docstring).
//
// Independence (see agent_cycle_counter_timing_props.v's header for the
// ghost-model-fitted-to-the-DUT failure this avoids): the checker never
// reads core.v's `opcode`, `word`, `ir`, `entering_execute`,
// `opcode_recognized` or `exec_done`. "Which instruction is committing
// and what is its opcode" is rebuilt from:
//   - `state` (DEBUG_PORTS): used ONLY to locate the FETCH_HI->EXECUTE
//     transition, i.e. which cycle mem_rdata carries a high byte. It is
//     the architectural FSM the spec itself names, not decode logic.
//   - `mem_rdata[7:3]` (port) on that cycle: the opcode, per the spec's
//     1-cycle SRAM latency. mem_rdata is a free input here, so the
//     solver can present any of the 32 opcodes -- nothing assumed away.
//   - `mem_addr[9:1]` (port) during FETCH_HI: the instruction's address,
//     used to check the next fetch goes to address+1 at port level.
//   - `mem_rdata[2:0]` (port) during FETCH_HI: the low byte's RR function
//     field (word[2:0]).
// Everything else read from DEBUG_PORTS (illegal_op_flag, flag, pc,
// return_valid, retaddr, ret_depth, call_ret_misuse_flag, halted, rf_we) is only
// ever the OBJECT of an assertion, never part of an antecedent that
// decides whether an assertion fires -- so a DUT bug in any of them
// cannot also silently disarm the check on it.
//
// Scope: bounded-depth BMC (DEFAULT_DEPTH=20), not an inductive proof.
// Regfile contents aren't exposed; "no register write" is checked via
// the regfile's write-enable (`rf_we`) in the commit cycle and in the
// following FETCH_LO (where a deferred LOAD/LOADX writeback would land).
// Assumes: "reset happens at step 0" and, for the two-thread core, "TSTART
// never commits" (thread 1 never runs; this file states single-thread NOP
// behaviour, e.g. PC+1 of the slot thread).

module core_illegal_opcode_props (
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
    input wire        mem_we,
    input wire [7:0]  mem_rdata,
    input wire        set_en,
    input wire        outb_en,
    input wire [7:0]  uo_out,
    input wire [2:0]  state,                 // DEBUG_PORTS
    input wire        flag,                  // DEBUG_PORTS
    input wire        illegal_op_flag,       // DEBUG_PORTS
    input wire        call_ret_misuse_flag,  // DEBUG_PORTS
    input wire        halted,                // DEBUG_PORTS
    input wire [8:0]  pc,                    // DEBUG_PORTS
    input wire        return_valid,          // DEBUG_PORTS
    input wire [8:0]  retaddr,               // DEBUG_PORTS
    input wire [2:0]  ret_depth,             // DEBUG_PORTS
    input wire        rf_we                  // DEBUG_PORTS
);

  // FSM encoding per docs/architecture.md's state order (LOAD, FETCH_LO,
  // FETCH_HI, EXECUTE).
  localparam S_FETCH_LO = 2'd1;
  localparam S_FETCH_HI = 2'd2;
  localparam S_EXECUTE  = 2'd3;

  // ======================================================================
  // Environment: a genuine reset occurs at step 0 (async reset; without
  // this all DUT/ghost state starts at solver garbage). rst_n is
  // otherwise free, so mid-trace resets are explored too.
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
  // Ghost model: previous-cycle snapshots, all from ports / observed
  // values, reset to 0.
  // ----------------------------------------------------------------------
  reg       p_valid;      // previous cycle was out of reset
  reg [1:0] p_state;
  reg       p_rexec;      // previous cycle was a reserved-opcode commit
  reg [8:0] g_fetch_pc;   // mem_addr[9:1] seen during the last FETCH_HI
  reg [2:0] g_fn;         // mem_rdata[2:0] (RR function) during FETCH_HI
  reg       p_v2ok;       // previous cycle was a legal ISA v2 (25-28) commit
  reg [4:0] p_op;
  reg [2:0] p_fn;
  reg [2:0] p_rd;
  reg [8:0] p_fetch_pc;
  reg       p_ill, p_flag, p_rv, p_crm;
  reg [8:0] p_pc, p_retaddr;
  reg [7:0] p_uo;

  // First EXECUTE cycle of an instruction: high byte is on mem_rdata.
  wire       entering = p_valid && (p_state == S_FETCH_HI) && (state == S_EXECUTE);
  wire [4:0] g_op     = mem_rdata[7:3];
  // XOR (19) and ADD (20) assigned 2026-10-23, the serial engine's
  // SCFG/STX/SRX/SRD (21-24) 2026-11-04 (parent edits), ISA v2's
  // RR/ALUI/ALUI2/CMPI (25-28) 2026-12; RR functions 6/7 stay illegal.
  // THREAD (29) 2026-12: cond 11 is illegal, cond 00/01/10 legal.
  wire       rr_bad   = (g_op == 5'd25) && (g_fn[2:1] == 2'b11);
  wire       th_bad   = (g_op == 5'd29) && (g_fn[1:0] == 2'b11);
  wire       r_exec   = rst_n && entering && ((g_op >= 5'd30) || rr_bad || th_bad);
  wire       v2_ok    = rst_n && entering && (g_op >= 5'd25) && (g_op <= 5'd29) && !rr_bad && !th_bad;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      p_valid    <= 1'b0;
      p_state    <= 2'd0;
      p_rexec    <= 1'b0;
      g_fetch_pc <= 9'd0;
      g_fn       <= 3'd0;
      p_v2ok     <= 1'b0;
      p_op       <= 5'd0;
      p_fn       <= 3'd0;
      p_rd       <= 3'd0;
      p_fetch_pc <= 9'd0;
      p_ill      <= 1'b0;
      p_flag     <= 1'b0;
      p_rv       <= 1'b0;
      p_crm      <= 1'b0;
      p_pc       <= 9'd0;
      p_retaddr  <= 9'd0;
      p_uo       <= 8'd0;
    end else begin
      p_valid    <= 1'b1;
      p_state    <= state;
      p_rexec    <= r_exec;
      if (state == S_FETCH_HI) begin
        g_fetch_pc <= mem_addr[9:1];
        g_fn       <= mem_rdata[2:0];
      end
      p_v2ok     <= v2_ok;
      p_op       <= g_op;
      p_fn       <= g_fn;
      p_rd       <= ret_depth;
      p_fetch_pc <= g_fetch_pc;
      p_ill      <= illegal_op_flag;
      p_flag     <= flag;
      p_rv       <= return_valid;
      p_crm      <= call_ret_misuse_flag;
      p_pc       <= pc;
      p_retaddr  <= retaddr;
      p_uo       <= uo_out;
    end
  end

  // Both this cycle and the previous one are out of reset.
  wire chk = rst_n && p_valid;

  // ======================================================================
  // Property 1 -- soundness: the flag rises only on the cycle right
  // after a reserved-opcode commit.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && !p_ill && illegal_op_flag) begin
      cover (1'b1);
      assert (p_rexec);
    end
  end

  // ======================================================================
  // Property 1b -- the ISA v2 encodings that became legal (RR fn 0-5,
  // ALUI, ALUI2, CMPI) leave the flag as it was. Implied by soundness for
  // a clear flag; stated directly, with a cover per opcode / RR boundary.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_v2ok) begin
      cover (p_op == 5'd25 && p_fn == 3'd0 && !p_ill);
      cover (p_op == 5'd25 && p_fn == 3'd5 && !p_ill);   // JR, last legal fn
      cover (p_op == 5'd26 && !p_ill);
      cover (p_op == 5'd27 && !p_ill);
      cover (p_op == 5'd28 && !p_ill);
      // (TSTART is assumed never to commit here; its illegal flag is
      // agent_core_threads_props.v's property 4.)
      cover (p_op == 5'd29 && p_fn[1:0] == 2'b01 && !p_ill);   // TSTOP
      cover (p_op == 5'd29 && p_fn[1:0] == 2'b10 && !p_ill);   // TID, highest legal opcode
      assert (illegal_op_flag == p_ill);
    end
  end

  // ======================================================================
  // Property 2 -- completeness: a reserved-opcode commit sets the flag,
  // visible the next cycle. Boundary covers: 29 cond 11, 30 (lowest
  // reserved opcode), 31 (highest), and RR function codes 6 and 7.
  // ======================================================================
  always @(posedge clk) begin
    if (r_exec) begin
      cover (g_op == 5'd29);
      cover (g_op == 5'd30);
      cover (g_op == 5'd31);
      cover (g_op == 5'd25 && g_fn == 3'd6);
      cover (g_op == 5'd25 && g_fn == 3'd7);
    end
    if (chk && p_rexec) begin
      cover (1'b1);
      assert (illegal_op_flag);
    end
  end

  // ======================================================================
  // Property 3 -- stickiness + reset value.
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_ill) begin
      cover (1'b1);
      assert (illegal_op_flag);
    end
    // first cycle after a reset: flag is 0
    if (rst_n && !p_valid) begin
      cover (1'b1);
      assert (!illegal_op_flag);
    end
  end

  // ======================================================================
  // Property 4 -- NOP behavior. (4a) in the commit cycle itself: no
  // memory write, no pin request, no regfile write. (4b) on the next
  // cycle: straight back to FETCH_LO (one EXECUTE cycle), not halted,
  // PC+1 (both the pc register and the port-level fetch address), and
  // flag / return_valid / retaddr / return-stack count /
  // call_ret_misuse_flag / uo_out unchanged, no deferred regfile writeback.
  // For RR fn 6/7 this also rules out a STOREX-style memory write or a
  // JR-style jump leaking into the illegal functions.
  // ======================================================================
  always @(posedge clk) begin
    if (r_exec) begin
      cover (1'b1);
      assert (!mem_we);
      assert (!set_en);
      assert (!outb_en);
      assert (!rf_we);
    end
    if (chk && p_rexec) begin
      cover (p_flag);
      cover (p_rv);
      cover (p_op == 5'd25 && p_fn == 3'd6);
      cover (p_op == 5'd25 && p_fn == 3'd7 && p_rv);
      assert (state == S_FETCH_LO);
      assert (!halted);
      assert (pc == p_pc + 9'd1);
      assert (mem_addr == {p_fetch_pc + 9'd1, 1'b0});
      assert (flag == p_flag);
      assert (return_valid == p_rv);
      assert (retaddr == p_retaddr);
      assert (ret_depth == p_rd);
      assert (call_ret_misuse_flag == p_crm);
      assert (uo_out == p_uo);
      assert (!rf_we);
    end
  end

endmodule

bind protocol_cpu_core core_illegal_opcode_props u_core_illegal_opcode_props (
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
    .mem_we              (mem_we),
    .mem_rdata           (mem_rdata),
    .set_en              (set_en),
    .outb_en             (outb_en),
    .uo_out              (uo_out),
    .state               (state),
    .flag                (flag),
    .illegal_op_flag     (illegal_op_flag),
    .call_ret_misuse_flag(call_ret_misuse_flag),
    .halted              (halted),
    .pc                  (pc),
    .return_valid        (return_valid),
    .retaddr             (retaddr),
    .ret_depth           (ret_depth),
    .rf_we               (rf_we)
);
