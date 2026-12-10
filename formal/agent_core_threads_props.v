// agent_core_threads_props.v
// Formal properties for src/cpu/core.v's two hardware threads
// (docs/threads.md; docs/isa.md opcode 29 THREAD and the HALT row).
// No assume beyond "reset at step 0": both threads are fully free --
// any program in memory (mem_rdata free), any pin levels (uio_sync
// free), any serial-engine handshake (ser_tx_full / ser_rx_avail /
// ser_rx_end free), TSTART/TSTOP at any time.
//
// Properties:
//   1. Isolation. A commit by thread c touches only thread c's
//      flag/pc/return stack and writes only thread c's registers
//      (regfile write address {rf_wtid, Rn}: rf_wtid == c), except the
//      deferred LOAD/LOADX writeback, which lands exactly the cycle after
//      the LOAD/LOADX commit and carries that committing thread's number.
//      TSTART/TSTOP touch exactly the other thread's pc/depth/run/park/
//      rdy as documented (its R0-R3 -- never written --, flag and return
//      stack entries kept). No non-commit cycle changes any thread's
//      pc/flag/return stack/run state.
//   2. Scheduler (threads.md rule 6). At every boundary (a commit or a
//      park) the other thread goes next if ready (running and not parked,
//      or parked with its condition latched -- then it resumes, no
//      fetch); otherwise the same thread continues if running; otherwise
//      IDLE (other parked) or the freeze (both stopped). A thread parks
//      only from its own non-resumed EXECUTE with the other ready; a
//      blocked EXECUTE with the other not ready holds. A parked thread
//      never fetches or holds the slot; a resumed EXECUTE commits in its
//      first cycle unless it is an SRX with a latched byte and the
//      deferred writeback lands then (then the
//      second). With thread 1 stopped the slot stays with thread 0; with
//      thread 1 never started nothing ever parks, idles or switches.
//   3. Parked condition latch (rules 4-5). rdy rises exactly the cycle
//      after the first cycle the parked instruction's condition holds
//      (DELAY: the timer -- the checker's own count from that
//      instruction's first EXECUTE cycle -- reached mantissa<<(exp*5);
//      WAIT: pin uio_sync[pin]==level, or the timeout, met recorded as the
//      pin match so met wins a tie; STX: slot free; SRX: byte, end, or
//      timeout, met = byte, end = end); met/end hold that cycle's outcome
//      and later changes do not undo it. A resumed commit commits the
//      latched outcome (WAIT/SRX flag = !met, SRX writes Rd iff met and
//      takes iff met||end, STX queues). A TSTART/TSTOP of a parked thread
//      clears park/rdy; the abandoned instruction never commits (TSTART
//      fetches from addr, TSTOP stops) and the THREAD commit itself writes
//      no register, flag of the other thread, ser_tx_we or ser_rx_take.
//   4. THREAD semantics: TSTART: other pc = addr, depth 0, running, not
//      parked; TSTOP: other stopped; TID: flag = cur; cond 11: illegal
//      flag set, nothing else; HALT stops only the committing thread and
//      `halted` (the freeze) is set iff both threads are stopped.
//   5. Bounded wait: a ready thread that does not hold the slot gets it
//      within 3 cycles (a counter of consecutive waiting cycles never
//      exceeds 3; auxiliary per-state bounds make it inductive).
//
// Observation: `exec_commit` (the strobe every commit effect is gated on)
// and `word` (the decoded instruction) name the committing instruction;
// everything else is asserted on. The parked condition is recomputed
// from the parked thread's saved word ir_q[t] and the free inputs, with
// the checker's own timer count (unsized `* 5`, see
// agent_cycle_counter_timing_props.v). Per-thread arrays arrive flat:
// element t of an N-bit array is bits [N*t +: N].

module core_threads_props (
    input wire        clk,
    input wire        rst_n,
    input wire [7:0]  uio_sync,
    input wire        ser_tx_full,
    input wire        ser_rx_avail,
    input wire        ser_rx_end,
    input wire        ser_tx_we,
    input wire        ser_rx_take,
    input wire [2:0]  state,                // DEBUG_PORTS
    input wire        cur,                  // DEBUG_PORTS
    input wire        resuming,             // DEBUG_PORTS
    input wire        entering_execute,     // DEBUG_PORTS
    input wire        halted,               // DEBUG_PORTS
    input wire        exec_commit,          // DEBUG_PORTS
    input wire [15:0] word,                 // DEBUG_PORTS
    input wire [17:0] pc_q,                 // DEBUG_PORTS {t1, t0}
    input wire [31:0] ir_q,                 // DEBUG_PORTS
    input wire [1:0]  flag_q,               // DEBUG_PORTS
    input wire [17:0] rs0_q,                // DEBUG_PORTS
    input wire [17:0] rs1_q,                // DEBUG_PORTS
    input wire [17:0] rs2_q,                // DEBUG_PORTS
    input wire [17:0] rs3_q,                // DEBUG_PORTS
    input wire [5:0]  depth_q,              // DEBUG_PORTS
    input wire [1:0]  run_q,                // DEBUG_PORTS
    input wire [1:0]  park_q,               // DEBUG_PORTS
    input wire [1:0]  rdy_q,                // DEBUG_PORTS
    input wire [1:0]  met_q,                // DEBUG_PORTS
    input wire [1:0]  end_q,                // DEBUG_PORTS
    input wire        rf_we,                // DEBUG_PORTS
    input wire        rf_wtid,              // DEBUG_PORTS
    input wire        pending_lx_writeback, // DEBUG_PORTS
    input wire        pending_lx_tid,       // DEBUG_PORTS
    input wire        illegal_op_flag,      // DEBUG_PORTS
    input wire [23:0] cnt_count,            // CHILD_DEBUG_PORTS (u_cycle_counter.count, thread 0)
    input wire [23:0] cnt_count1            // CHILD_DEBUG_PORTS (u_cycle_counter1.count, thread 1)
);

  localparam S_LOAD = 3'd0;
  localparam S_FL   = 3'd1;
  localparam S_FH   = 3'd2;
  localparam S_EX   = 3'd3;
  localparam S_IDLE = 3'd4;

  localparam OP_HALT   = 5'd1;
  localparam OP_DELAY  = 5'd9;
  localparam OP_WAIT   = 5'd10;
  localparam OP_LOAD   = 5'd14;
  localparam OP_LOADX  = 5'd18;
  localparam OP_STX    = 5'd22;
  localparam OP_SRX    = 5'd23;
  localparam OP_THREAD = 5'd29;

  // ======================================================================
  // Environment: genuine reset at step 0. Everything free afterwards.
  // ======================================================================
  initial assume (!rst_n);

  // ----------------------------------------------------------------------
  // Helpers.
  // ----------------------------------------------------------------------
  function [8:0] s9(input [17:0] v, input t);
    s9 = t ? v[17:9] : v[8:0];
  endfunction
  function [15:0] s16(input [31:0] v, input t);
    s16 = t ? v[31:16] : v[15:0];
  endfunction
  function [2:0] s3(input [5:0] v, input t);
    s3 = t ? v[5:3] : v[2:0];
  endfunction

  // Blocking instruction's timeout/delay in cycles (docs/isa.md DELAY,
  // WAIT, SRX rows); 0 for others. Unsized 5: no truncation.
  function [31:0] tgt_f(input [15:0] iw);
    case (iw[15:11])
      OP_DELAY: tgt_f = {23'd0, iw[8:0]} << (iw[10:9] * 5);
      OP_WAIT:  tgt_f = {27'd0, iw[4:0]} << (iw[10:9] * 5);
      OP_SRX:   tgt_f = {25'd0, iw[6:0]} << (iw[8:7] * 5);
      default:  tgt_f = 32'd0;
    endcase
  endfunction
  // Has a running timer (DELAY always; WAIT/SRX unless mantissa 0).
  function timed_f(input [15:0] iw);
    timed_f = (iw[15:11] == OP_DELAY) ||
              (iw[15:11] == OP_WAIT && iw[4:0] != 5'd0) ||
              (iw[15:11] == OP_SRX  && iw[6:0] != 7'd0);
  endfunction
  function blocking_f(input [4:0] o);
    blocking_f = (o == OP_DELAY) || (o == OP_WAIT) || (o == OP_STX) || (o == OP_SRX);
  endfunction

  // ----------------------------------------------------------------------
  // Decode of the instruction in EXECUTE, commits, readiness.
  // ----------------------------------------------------------------------
  wire [4:0] op    = word[15:11];
  wire [1:0] cnd   = word[1:0];
  wire [8:0] addr  = word[10:2];
  wire       is_th = (op == OP_THREAD);
  wire       t_start = is_th && (cnd == 2'b00);
  wire       t_stop  = is_th && (cnd == 2'b01);
  wire       t_tid   = is_th && (cnd == 2'b10);
  wire       t_bad   = is_th && (cnd == 2'b11);
  wire       is_halt = (op == OP_HALT);
  wire       is_lx   = (op == OP_LOAD) || (op == OP_LOADX);

  // A commit: the strobe all commit effects are gated on, outside the
  // HALT freeze (where EXECUTE of the HALT stays decoded).
  wire com    = rst_n && exec_commit && !halted;
  wire oth    = ~cur;
  wire ready0 = run_q[0] && (!park_q[0] || rdy_q[0]);
  wire ready1 = run_q[1] && (!park_q[1] || rdy_q[1]);
  wire oready = cur ? ready0 : ready1;
  wire slot   = (state == S_FL) || (state == S_FH) || (state == S_EX);

  // ----------------------------------------------------------------------
  // Per-thread timer: thread t's countdown (cnt_count / cnt_count1). Its
  // timing (load target-1, -1 per cycle, hold at 0; expired = 0 outside a
  // load cycle) is cycle_counter.v's, proven in
  // agent_cycle_counter_timing_props.v; here, property 3f: each is
  // (re)loaded only on its own thread's first EXECUTE cycle, with that
  // instruction's target, so a parked thread's timer counts from its own
  // first EXECUTE cycle and the other thread never disturbs it. A parked
  // thread is never in its load cycle, so its timer has expired iff its
  // count is 0.
  // ----------------------------------------------------------------------
  wire        ent0 = rst_n && (state == S_EX) && entering_execute && !cur;
  wire        ent1 = rst_n && (state == S_EX) && entering_execute &&  cur;

  wire [15:0] iw0 = ir_q[15:0];
  wire [15:0] iw1 = ir_q[31:16];
  wire        xp0 = timed_f(iw0) && (cnt_count  == 24'd0);
  wire        xp1 = timed_f(iw1) && (cnt_count1 == 24'd0);
  wire        pin0 = (uio_sync[iw0[8:6]] == iw0[5]);
  wire        pin1 = (uio_sync[iw1[8:6]] == iw1[5]);

  // The parked instruction's condition this cycle, and its outcome.
  wire c0 = (iw0[15:11] == OP_DELAY) ? xp0 :
            (iw0[15:11] == OP_WAIT)  ? (pin0 || xp0) :
            (iw0[15:11] == OP_STX)   ? !ser_tx_full :
            (iw0[15:11] == OP_SRX)   ? (ser_rx_avail || ser_rx_end || xp0) : 1'b1;
  wire c1 = (iw1[15:11] == OP_DELAY) ? xp1 :
            (iw1[15:11] == OP_WAIT)  ? (pin1 || xp1) :
            (iw1[15:11] == OP_STX)   ? !ser_tx_full :
            (iw1[15:11] == OP_SRX)   ? (ser_rx_avail || ser_rx_end || xp1) : 1'b1;
  wire m0 = (iw0[15:11] == OP_WAIT) ? pin0 : ser_rx_avail;
  wire m1 = (iw1[15:11] == OP_WAIT) ? pin1 : ser_rx_avail;
  wire [1:0] cnd_now = {c1, c0};
  wire [1:0] met_now = {m1, m0};
  wire [1:0] wm_op   = {(iw1[15:11] == OP_WAIT) || (iw1[15:11] == OP_SRX),
                        (iw0[15:11] == OP_WAIT) || (iw0[15:11] == OP_SRX)};
  wire [1:0] srx_op  = {(iw1[15:11] == OP_SRX), (iw0[15:11] == OP_SRX)};

  // ----------------------------------------------------------------------
  // Bounded-wait model: consecutive cycles a ready thread is kept out of
  // the slot.
  // ----------------------------------------------------------------------
  wire w0 = rst_n && !halted && (state != S_LOAD) && ready0 && !(cur == 1'b0 && slot);
  wire w1 = rst_n && !halted && (state != S_LOAD) && ready1 && !(cur == 1'b1 && slot);
  reg  [2:0] wr0, wr1;
  wire [2:0] wc0 = !w0 ? 3'd0 : (wr0 == 3'd7) ? 3'd7 : wr0 + 3'd1;
  wire [2:0] wc1 = !w1 ? 3'd0 : (wr1 == 3'd7) ? 3'd7 : wr1 + 3'd1;

  // Ghosts: thread 1 ever ran since reset; cycles since a latch.
  reg        ever1_r;
  wire       ever1 = ever1_r || run_q[1];
  reg  [3:0] lr0, lr1;

  // ----------------------------------------------------------------------
  // Previous-cycle snapshots.
  // ----------------------------------------------------------------------
  reg        p_v;
  reg [2:0]  p_state;
  reg        p_cur, p_res, p_com, p_halted, p_oready, p_opark, p_orun;
  reg        p_tstart, p_tstop, p_tid, p_tbad, p_halt, p_lx, p_th;
  reg [4:0]  p_op;
  reg [8:0]  p_addr;
  reg [17:0] p_pc_q, p_rs0, p_rs1, p_rs2, p_rs3;
  reg [5:0]  p_depth;
  reg [1:0]  p_flag, p_run, p_park, p_rdy, p_met, p_end, p_cnd, p_xmet;
  reg        p_xend, p_ill, p_ent0, p_ent1;
  reg [15:0] p_word;
  reg [23:0] p_cnt0, p_cnt1;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      wr0 <= 3'd0;  wr1 <= 3'd0;
      ever1_r <= 1'b0;
      lr0 <= 4'd0;  lr1 <= 4'd0;
      p_v <= 1'b0;  p_state <= 3'd0;
      p_cur <= 1'b0; p_res <= 1'b0; p_com <= 1'b0; p_halted <= 1'b0;
      p_oready <= 1'b0; p_opark <= 1'b0; p_orun <= 1'b0;
      p_tstart <= 1'b0; p_tstop <= 1'b0; p_tid <= 1'b0; p_tbad <= 1'b0;
      p_halt <= 1'b0; p_lx <= 1'b0; p_th <= 1'b0;
      p_op <= 5'd0; p_addr <= 9'd0;
      p_pc_q <= 18'd0; p_rs0 <= 18'd0; p_rs1 <= 18'd0; p_rs2 <= 18'd0; p_rs3 <= 18'd0;
      p_depth <= 6'd0;
      p_flag <= 2'd0; p_run <= 2'd0; p_park <= 2'd0; p_rdy <= 2'd0;
      p_met <= 2'd0; p_end <= 2'd0; p_cnd <= 2'd0; p_xmet <= 2'd0;
      p_xend <= 1'b0; p_ill <= 1'b0; p_ent0 <= 1'b0; p_ent1 <= 1'b0;
      p_word <= 16'd0; p_cnt0 <= 24'd0; p_cnt1 <= 24'd0;
    end else begin
      wr0 <= wc0;
      wr1 <= wc1;
      ever1_r <= ever1;
      lr0 <= (park_q[0] && !rdy_q[0] && c0) ? 4'd1 :
             (park_q[0] &&  rdy_q[0] && lr0 != 4'd15) ? lr0 + 4'd1 : lr0;
      lr1 <= (park_q[1] && !rdy_q[1] && c1) ? 4'd1 :
             (park_q[1] &&  rdy_q[1] && lr1 != 4'd15) ? lr1 + 4'd1 : lr1;
      p_v <= 1'b1;
      p_state <= state;
      p_cur <= cur; p_res <= resuming; p_com <= com; p_halted <= halted;
      p_oready <= oready; p_opark <= park_q[oth]; p_orun <= run_q[oth];
      p_tstart <= t_start; p_tstop <= t_stop; p_tid <= t_tid; p_tbad <= t_bad;
      p_halt <= is_halt; p_lx <= is_lx; p_th <= is_th;
      p_op <= op; p_addr <= addr;
      p_pc_q <= pc_q; p_rs0 <= rs0_q; p_rs1 <= rs1_q; p_rs2 <= rs2_q; p_rs3 <= rs3_q;
      p_depth <= depth_q;
      p_flag <= flag_q; p_run <= run_q; p_park <= park_q; p_rdy <= rdy_q;
      p_met <= met_q; p_end <= end_q; p_cnd <= cnd_now; p_xmet <= met_now;
      p_xend <= ser_rx_end; p_ill <= illegal_op_flag;
      p_ent0 <= ent0; p_ent1 <= ent1;
      p_word <= word; p_cnt0 <= cnt_count; p_cnt1 <= cnt_count1;
    end
  end

  wire chk = rst_n && p_v;
  wire po  = ~p_cur;   // the other thread, as of the previous cycle
  // The previous cycle's commit was a TSTART/TSTOP aimed at thread t.
  wire [1:0] p_kill = {p_com && (p_tstart || p_tstop) && (p_cur == 1'b0),
                       p_com && (p_tstart || p_tstop) && (p_cur == 1'b1)};

  // ======================================================================
  // Property 1 -- isolation.
  // ======================================================================
  always @(posedge clk) begin
    // 1a. No commit, no architectural change (pc, flag, return stack,
    //     run state) for either thread; the HALT freeze included.
    if (chk && !p_com && p_state != S_LOAD) begin
      cover (p_state == S_IDLE);
      cover (p_state == S_EX && p_park != 2'b00 && !p_halted);
      cover (p_halted);
      assert (pc_q == p_pc_q);
      assert (flag_q == p_flag);
      assert (rs0_q == p_rs0 && rs1_q == p_rs1 && rs2_q == p_rs2 && rs3_q == p_rs3);
      assert (depth_q == p_depth);
      assert (run_q == p_run);
    end
    // 1b. A commit by thread c leaves the other thread's flag and return
    //     stack entries alone, and its pc/depth/run/park/rdy unless the
    //     commit is a TSTART/TSTOP (then exactly the documented fields).
    if (chk && p_com) begin
      cover (p_cur == 1'b1 && !p_th);
      cover (p_cur == 1'b0 && p_run[1] && !p_th);
      cover (p_tstart && p_run[po]);
      assert (flag_q[po] == p_flag[po]);
      assert (s9(rs0_q, po) == s9(p_rs0, po));
      assert (s9(rs1_q, po) == s9(p_rs1, po));
      assert (s9(rs2_q, po) == s9(p_rs2, po));
      assert (s9(rs3_q, po) == s9(p_rs3, po));
      assert (s9(pc_q, po)  == (p_tstart ? p_addr : s9(p_pc_q, po)));
      assert (s3(depth_q, po) == (p_tstart ? 3'd0 : s3(p_depth, po)));
      assert (run_q[po]  == (p_tstart ? 1'b1 : p_tstop ? 1'b0 : p_run[po]));
      assert (park_q[po] == ((p_tstart || p_tstop) ? 1'b0 : p_park[po]));
      if (p_tstart || p_tstop) assert (!rdy_q[po]);
    end
    // 1c. Register writes: an EXECUTE write is the committing thread's;
    //     the deferred LOAD/LOADX writeback lands exactly the cycle after
    //     the LOAD/LOADX commit, tagged with the thread that committed it.
    if (rst_n && rf_we && !pending_lx_writeback) begin
      cover (cur == 1'b1);
      cover (cur == 1'b0 && run_q[1]);
      assert (com);
      assert (rf_wtid == cur);
    end
    if (chk) begin
      cover (pending_lx_writeback && cur != p_cur);
      cover (pending_lx_writeback && p_cur == 1'b1);
      assert (pending_lx_writeback == (p_com && p_lx));
    end
    if (chk && pending_lx_writeback) begin
      cover (state == S_EX && resuming);
      cover (p_cur == 1'b1 && cur == 1'b0);
      assert (rf_we);
      assert (rf_wtid == p_cur);
      assert (pending_lx_tid == p_cur);
    end
    if (rst_n && !p_v) begin
      cover (1'b1);
      assert (!pending_lx_writeback);
    end
  end

  // ======================================================================
  // Property 2 -- scheduler.
  // ======================================================================
  always @(posedge clk) begin
    // 2a. After a commit.
    if (chk && p_com) begin
      cover (p_oready && p_opark);                       // switch into a resume
      cover (p_oready && !p_opark && !p_tstart);         // alternation
      cover (!p_oready && p_orun && !p_halt);            // other parked, same continues
      cover (p_halt && !p_oready && p_orun);             // -> IDLE
      cover (p_halt && !p_orun);                         // -> freeze
      if (p_tstart) begin
        assert (cur == po && state == S_FL && !resuming);
      end else if (p_tstop) begin
        assert (cur == p_cur && state == S_FL && !resuming);
      end else if (p_oready) begin
        assert (cur == po);
        assert (p_opark ? (state == S_EX && resuming) : (state == S_FL && !resuming));
      end else if (p_halt) begin
        assert (p_orun ? (state == S_IDLE && cur == p_cur && !halted) : halted);
      end else begin
        assert (cur == p_cur && state == S_FL && !resuming);
      end
    end
    // 2b. A blocked (non-committing) EXECUTE parks iff it is not a resume
    //     and the other is ready; otherwise it holds.
    if (chk && p_state == S_EX && !p_com && !p_halted) begin
      cover (!p_res && p_oready && p_opark);
      cover (!p_res && p_oready && !p_opark);
      cover (!p_res && !p_oready && p_orun);
      cover (p_res);
      if (!p_res && p_oready) begin
        assert (park_q[p_cur] && !rdy_q[p_cur]);
        assert (cur == po);
        assert (p_opark ? (state == S_EX && resuming) : (state == S_FL && !resuming));
      end else begin
        assert (state == S_EX && cur == p_cur && resuming == p_res);
        assert (park_q[p_cur] == p_park[p_cur]);
      end
    end
    // 2c. A thread parks only from its own non-resumed blocked EXECUTE
    //     with the other thread ready.
    if (chk && !p_park[0] && park_q[0]) begin
      cover (p_run[1]);
      assert (p_state == S_EX && !p_halted && p_cur == 1'b0 && !p_res && !p_com && p_oready);
    end
    if (chk && !p_park[1] && park_q[1]) begin
      cover (p_run[0]);
      assert (p_state == S_EX && !p_halted && p_cur == 1'b1 && !p_res && !p_com && p_oready);
    end
    // 2d. A parked thread never fetches; the slot holder runs; a parked
    //     thread holds EXECUTE only to finish its latched instruction.
    if (rst_n && (state == S_FL || state == S_FH)) begin
      cover (cur == 1'b1 && park_q[0]);
      assert (!park_q[cur] && run_q[cur]);
    end
    if (rst_n && state == S_EX && !halted) begin
      cover (resuming);
      cover (!resuming && park_q[oth]);
      assert (run_q[cur]);
      assert (park_q[cur] == resuming);
    end
    if (rst_n && resuming) begin
      cover (cur == 1'b1);
      assert (state == S_EX && !entering_execute && park_q[cur] && rdy_q[cur]);
      assert (blocking_f(op) && word == s16(ir_q, cur));
    end
    // 2e. A resumed EXECUTE commits in its first cycle, or -- only an
    //     SRX whose latched outcome is a byte (it needs the register write
    //     port) -- in its second when the deferred writeback lands in the
    //     first (threads.md rule 5).
    if (chk && state == S_EX && resuming) begin
      cover (!com);
      cover (com && p_state == S_EX && p_res);
      cover (com && pending_lx_writeback);
      assert (com || (pending_lx_writeback && op == OP_SRX && met_q[cur] &&
                      !(p_state == S_EX && p_res && p_cur == cur)));
    end
    // 2f. IDLE: the slot owner stopped, the other parked; leaves only to
    //     resume the other once its condition is latched.
    if (rst_n && state == S_IDLE) begin
      cover (cur == 1'b1);
      assert (!run_q[cur] && run_q[oth] && park_q[oth] && !halted);
    end
    if (chk && p_state == S_IDLE) begin
      cover (p_oready);
      cover (!p_oready);
      if (p_oready) assert (cur == po && state == S_EX && resuming);
      else          assert (state == S_IDLE && cur == p_cur);
    end
    // 2g. Thread 1 stopped: the slot stays with thread 0. Never started:
    //     the core is the single-thread one (no park, idle, resume).
    if (rst_n && !run_q[1] && slot && !halted) begin
      cover (state == S_FL && ever1);
      assert (cur == 1'b0);
    end
    if (rst_n && !ever1) begin
      cover (state == S_EX && !halted);
      assert (cur == 1'b0 && park_q == 2'b00 && rdy_q == 2'b00);
      assert (state != S_IDLE && !resuming && !pending_lx_tid);
    end
  end

  // ======================================================================
  // Property 3 -- parked condition latch, resume, abandonment.
  // ======================================================================
  genvar t;
  generate
    for (t = 0; t < 2; t = t + 1) begin : g_latch
      always @(posedge clk) begin
        // 3a. Parked, not yet latched: rdy rises exactly after the first
        //     cycle the condition holds, with that cycle's outcome.
        if (chk && !p_halted && p_park[t] && !p_rdy[t] && !p_kill[t]) begin
          cover (!p_cnd[t]);
          cover (p_cnd[t] && s16(ir_q, t) >> 11 == OP_DELAY);
          cover (p_cnd[t] && s16(ir_q, t) >> 11 == OP_WAIT &&  p_xmet[t]);
          cover (p_cnd[t] && s16(ir_q, t) >> 11 == OP_WAIT && !p_xmet[t]);   // timeout
          cover (p_cnd[t] && s16(ir_q, t) >> 11 == OP_STX);
          cover (p_cnd[t] && srx_op[t] && !p_xmet[t] && p_xend);
          assert (park_q[t]);
          assert (rdy_q[t] == p_cnd[t]);
          if (p_cnd[t] && wm_op[t]) assert (met_q[t] == p_xmet[t]);
          if (p_cnd[t] && srx_op[t]) assert (end_q[t] == p_xend);
        end
        // 3b. Latched: stays latched, outcome frozen, until resumed or
        //     abandoned.
        if (chk && !p_halted && p_park[t] && p_rdy[t] && !p_kill[t] &&
            !(p_com && p_cur == t)) begin
          cover (p_met[t] != met_now[t] && wm_op[t]);
          assert (park_q[t] && rdy_q[t]);
          assert (met_q[t] == p_met[t] && end_q[t] == p_end[t]);
        end
        // 3c. TSTART/TSTOP of a parked thread abandons the instruction.
        if (chk && p_kill[t]) begin
          cover (p_park[t] && p_tstart);
          cover (p_park[t] && p_tstop);
          cover (p_park[t] && p_rdy[t]);
          assert (!park_q[t] && !rdy_q[t]);
        end
      end
    end
  endgenerate

  always @(posedge clk) begin
    // 3d. The THREAD commit itself: no register write, no engine strobe
    //     (the abandoned instruction's byte is neither taken nor queued).
    if (com && is_th) begin
      cover (t_start && park_q[oth]);
      cover (t_stop && park_q[oth]);
      assert (!rf_we && !ser_tx_we && !ser_rx_take);
    end
    // 3e. A resumed commit commits the latched outcome.
    if (com && resuming) begin
      cover (op == OP_SRX && met_q[cur]);
      cover (op == OP_SRX && !met_q[cur] && end_q[cur]);
      cover (op == OP_STX);
      cover (op == OP_DELAY);
      cover (op == OP_WAIT && !met_q[cur]);
      cover (pending_lx_writeback && op != OP_SRX);
      cover (pending_lx_writeback && op == OP_SRX && !met_q[cur]);
      assert (!(pending_lx_writeback && op == OP_SRX && met_q[cur]));
      assert (ser_tx_we == (op == OP_STX));
      assert (ser_rx_take == (op == OP_SRX && (met_q[cur] || end_q[cur])));
      // the resumed instruction's own write (a landing writeback is 1c's)
      assert ((rf_we && !pending_lx_writeback) == (op == OP_SRX && met_q[cur]));
    end
    if (chk && p_com && p_res) begin
      cover (p_op == OP_WAIT && p_met[p_cur]);
      cover (p_op == OP_SRX && !p_met[p_cur]);
      assert (!park_q[p_cur] && !rdy_q[p_cur]);
      if (p_op == OP_WAIT || p_op == OP_SRX) assert (flag_q[p_cur] == !p_met[p_cur]);
    end
  end

  // 3f. Per-thread timer: thread t's countdown is reloaded only on its
  //     own first EXECUTE cycle, then with that instruction's target - 1
  //     (0 for a target of 0); otherwise it counts down to 0 and holds.
  //     (A WAIT/SRX without timeout loads nothing: its count runs on,
  //     unused.)
  always @(posedge clk) begin
    if (chk && !(p_ent0 && timed_f(p_word))) begin
      cover (p_cnt0 != 24'd0 && cur);
      assert (cnt_count  == ((p_cnt0 == 24'd0) ? 24'd0 : p_cnt0 - 24'd1));
    end
    if (chk && !(p_ent1 && timed_f(p_word))) begin
      cover (p_cnt1 != 24'd0 && !cur);
      assert (cnt_count1 == ((p_cnt1 == 24'd0) ? 24'd0 : p_cnt1 - 24'd1));
    end
    if (chk && (p_ent0 || p_ent1) && timed_f(p_word)) begin
      cover (p_ent1 && p_word[15:11] == OP_DELAY && p_word[8:0] >= 9'd2);
      cover (p_ent0 && p_word[15:11] == OP_SRX);
      assert ((p_ent1 ? cnt_count1 : cnt_count) ==
              ((tgt_f(p_word) == 32'd0) ? 24'd0 : (tgt_f(p_word) - 32'd1)));
    end
  end

  // ======================================================================
  // Property 4 -- THREAD and HALT semantics (own-thread side; the other
  // thread's side is 1b).
  // ======================================================================
  always @(posedge clk) begin
    if (chk && p_com && p_th) begin
      cover (p_tstart);
      cover (p_tstop);
      cover (p_tid && p_cur == 1'b1);
      cover (p_tid && p_cur == 1'b0);
      cover (p_tbad);
      assert (s9(pc_q, p_cur) == s9(p_pc_q, p_cur) + 9'd1);
      assert (s3(depth_q, p_cur) == s3(p_depth, p_cur));
      assert (run_q[p_cur]);
      assert (flag_q[p_cur] == (p_tid ? p_cur : p_flag[p_cur]));
      assert (illegal_op_flag == (p_tbad ? 1'b1 : p_ill));
    end
    if (chk && p_com && p_tbad) begin
      cover (p_run[po]);
      assert (run_q[po] == p_run[po] && park_q[po] == p_park[po]);
      assert (s9(pc_q, po) == s9(p_pc_q, po));
    end
    if (chk && p_com && p_halt) begin
      cover (p_run[po]);
      cover (!p_run[po]);
      assert (!run_q[p_cur]);
      assert (s9(pc_q, p_cur) == s9(p_pc_q, p_cur));
      assert (run_q[po] == p_run[po]);
      assert (halted == !p_run[po]);
    end
    // The freeze is exactly "both stopped" once started.
    if (rst_n && state != S_LOAD) begin
      cover (halted && cur == 1'b1);
      cover (!halted && !run_q[0]);
      assert (halted == (!run_q[0] && !run_q[1]));
    end
    if (chk && p_halted) begin
      cover (1'b1);
      assert (halted && state == p_state && cur == p_cur);
    end
  end

  // ======================================================================
  // Property 5 -- bounded wait.
  // ======================================================================
  always @(posedge clk) begin
    if (rst_n && w0) begin
      cover (wc0 == 3'd3);
      cover (wc0 == 3'd2 && state == S_EX);
      assert (wc0 <= 3'd3);
    end
    if (rst_n && w1) begin
      cover (wc1 == 3'd3);
      cover (wc1 == 3'd1 && state == S_IDLE);
      assert (wc1 <= 3'd3);
    end
    // Auxiliary (inductive form): the slot holder's progress bounds the
    // wait so far.
    if (rst_n && (w0 || w1)) begin
      cover (state == S_FL);
      cover (state == S_EX && !entering_execute);
      if (state == S_FL)                        assert ((wc0 | wc1) <= 3'd1);
      if (state == S_FH)                        assert ((wc0 | wc1) <= 3'd2);
      if (state == S_EX && !entering_execute)   assert ((wc0 | wc1) <= 3'd2);
      if (state == S_IDLE)                      assert ((wc0 | wc1) <= 3'd1);
    end
    // Latch-to-commit latency (threads.md: a done DELAY/WAIT "waits at
    // most 4 more cycles"; 5 only for an SRX with a byte whose resume
    // meets the other thread's LOAD/LOADX writeback). lr counts cycles
    // since the cycle the condition held; while the latched thread waits
    // it equals the bounded-wait count (inductive link).
    if (rst_n && state == S_EX && resuming) begin
      cover ((cur ? lr1 : lr0) == 4'd4 && com);
      cover ((cur ? lr1 : lr0) == 4'd4 && com && pending_lx_writeback);
      cover ((cur ? lr1 : lr0) == 4'd5 && com);
      assert ((cur ? lr1 : lr0) <= ((op == OP_SRX && met_q[cur]) ? 4'd5 : 4'd4));
      assert ((cur ? lr1 : lr0) >= 4'd1);
    end
    if (rst_n && park_q[0] && rdy_q[0] && !(resuming && !cur)) begin
      cover (lr0 == 4'd3);
      assert ({1'b0, wc0} == lr0);
    end
    if (rst_n && park_q[1] && rdy_q[1] && !(resuming && cur)) begin
      cover (lr1 == 4'd3);
      assert ({1'b0, wc1} == lr1);
    end
  end

  // ======================================================================
  // Auxiliary invariants for k-induction (each itself proven).
  // ======================================================================
  always @(posedge clk) begin
    if (rst_n) begin
      cover (state == S_EX);
      assert (state <= S_IDLE);
      assert (!entering_execute || (state == S_EX && !resuming));
      assert (!halted || (state == S_EX && !entering_execute && !resuming));
      assert (!halted || op == OP_HALT);
      assert (!rdy_q[0] || park_q[0]);
      assert (!rdy_q[1] || park_q[1]);
      assert (!park_q[0] || (run_q[0] && blocking_f(iw0[15:11])));
      assert (!park_q[1] || (run_q[1] && blocking_f(iw1[15:11])));
      assert (!park_q[0] || !park_q[1] || state == S_EX || state == S_IDLE);
      assert (!pending_lx_writeback || state != S_FH);
    end
    if (rst_n && state == S_LOAD) begin
      cover (1'b1);
      assert (run_q == 2'b00 && park_q == 2'b00 && rdy_q == 2'b00);
      assert (!halted && !resuming && !entering_execute && cur == 1'b0);
    end
    if (chk) begin
      cover (state == S_FH);
      if (state == S_FH) assert (p_state == S_FL && p_cur == cur);
      if (state == S_EX && entering_execute) assert (p_state == S_FH && p_cur == cur);
      if (state == S_FL) assert (p_state == S_LOAD || p_com || (p_state == S_EX && !p_res && p_oready));
    end
  end

endmodule

bind protocol_cpu_core core_threads_props u_core_threads_props (
    .clk                 (clk),
    .rst_n               (rst_n),
    .uio_sync            (uio_sync),
    .ser_tx_full         (ser_tx_full),
    .ser_rx_avail        (ser_rx_avail),
    .ser_rx_end          (ser_rx_end),
    .ser_tx_we           (ser_tx_we),
    .ser_rx_take         (ser_rx_take),
    .state               (state),
    .cur                 (cur),
    .resuming            (resuming),
    .entering_execute    (entering_execute),
    .halted              (halted),
    .exec_commit         (exec_commit),
    .word                (word),
    .pc_q                (pc_q),
    .ir_q                (ir_q),
    .flag_q              (flag_q),
    .rs0_q               (rs0_q),
    .rs1_q               (rs1_q),
    .rs2_q               (rs2_q),
    .rs3_q               (rs3_q),
    .depth_q             (depth_q),
    .run_q               (run_q),
    .park_q              (park_q),
    .rdy_q               (rdy_q),
    .met_q               (met_q),
    .end_q               (end_q),
    .rf_we               (rf_we),
    .rf_wtid             (rf_wtid),
    .pending_lx_writeback(pending_lx_writeback),
    .pending_lx_tid      (pending_lx_tid),
    .illegal_op_flag     (illegal_op_flag),
    .cnt_count           (u_cycle_counter.count),
    .cnt_count1          (u_cycle_counter1.count)
);
