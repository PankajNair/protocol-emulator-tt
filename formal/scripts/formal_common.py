"""Shared plumbing for run_formal.py / vacuity_check.py.

Toolchain recipe ported from the sibling 5-Stage-Pipelined-RISC-V-Processor
project's ooo/scripts/formal_common.py -- same yosys/z3 install, same
confirmed-working recipe (yosys 0.69, z3 4.16.0), no SymbiYosys/Verific:

    yosys: read_verilog -sv <srcs>; hierarchy -top <top>; prep -flatten;
           async2sync; chformal -lower; dffunmap; write_smt2 -wires <out.smt2>
    yosys-smtbmc -s z3 --presat -t <depth> <out.smt2>   (assert/BMC pass)
    yosys-smtbmc -s z3 -c -t <depth> <out.smt2>          (cover/vacuity pass)

`async2sync; chformal -lower; dffunmap` before `write_smt2` is NOT
optional -- confirmed in the sibling project via a deliberately wrong
assertion (assert(1'b0) silently reported PASSED without this exact
pass sequence, since write_smt2 scans for legacy $assert/$cover cells,
not the newer $check cells SV immediate assertions compile to).
`dffunmap` is required for any module with an async-reset always block
(`always @(posedge clk or negedge rst_n)`, which every module in this
project uses) -- without it, write_smt2 errors outright on $sdff cells.
Every props file added to this project gets the same "confirmed FAILED
on a deliberately broken mutant" treatment before being trusted --
see formal/AGENT_CONTRACT.md.

`bind` is parsed by this yosys build but never elaborated -- a bound
checker's cells silently vanish, no diagnostic. So this project never
uses `bind` for the actual formal run either (a props file's trailing
`bind` statement is documentation-only, mirroring how a real DUT
instantiation would wire it): a sibling-instantiation wrapper
instantiates DUT and checker as siblings, wired by same-named top-level
wires. A checker needing DUT-internal (non-port) state gets it via a
scratch debug-copy of the DUT's source with extra `dbg_<signal>`
output ports added (see DEBUG_PORTS below) -- the real src/ is never
modified, the copy lives under SCRATCH_DIR, regenerated fresh every run.

Trimmed relative to the sibling project's version: this project's DUT
sources are plain ANSI Verilog with packed-only ports (no unpacked-
array *ports* to normalize), and target-module identification comes
from parsing the props file's trailing `bind <target> <checker> ...`
line directly (matching the sibling project's own convention) rather
than a separate marker comment.
"""

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
FORMAL_DIR = REPO_ROOT / "formal"
# FORMAL_SCRATCH overrides it, so parallel runs (agents, mutant sweeps)
# don't overwrite each other's debug copies
SCRATCH_DIR = Path(os.environ.get("FORMAL_SCRATCH", "/tmp/protocol_emulator_formal_scratch"))

# isa_defs.v has no module, just `define`s core.v/cycle_counter.v/
# pin_ctrl.v rely on via file-order visibility, not `include` (see
# src/cpu/core.v's own header for why) -- always read first, same
# convention as info.yaml's source_files / test/Makefile's
# PROJECT_SOURCES.
ISA_DEFS = SRC_DIR / "cpu" / "isa_defs.v"

# BMC depth. Bounded-depth BMC, not an unbounded inductive proof --
# same caveat the sibling project's toolchain carries. 20 is enough to
# exercise a handful of full LOAD-cycle/reload sequences on
# cycle_counter.v's own timescale without the query blowing up; revisit
# per-property if a future props file's antecedent needs more depth to
# say anything meaningful (sibling project's own DEFAULT_DEPTH
# comment explains the tradeoff this mirrors).
DEFAULT_DEPTH = 20

# Modules a target needs alongside it to elaborate (submodules it
# instantiates, transitively). Mirrors info.yaml/test/Makefile's own
# source lists. Empty by default -- most targets here are leaves.
EXTRA_SRCS = {
    "protocol_cpu_core": ["cpu/regfile.v", "io/cycle_counter.v"],
    # chip-level props: the whole design, with the SRAM macro replaced by
    # formal/models/sram_anyseq.v (read data unconstrained every cycle)
    "tt_um_pankajnair_protocol_emulator": ["cpu/regfile.v", "io/cycle_counter.v", "cpu/core.v",
                                           "io/pin_ctrl.v", "io/ser_engine.v", "mem/mem.v",
                                           "../formal/models/sram_anyseq.v"],
}

# Debug output ports a checker is permitted to observe on a target
# module's INTERNAL (non-port) state. {target_module: {signal_name:
# (packed_type_str, n_elems_or_None)}} -- n_elems is an int only for a
# genuinely unpacked array (e.g. pin_ctrl.v's `mode`/`drv`, declared
# `reg [1:0] mode [0:7]` / `reg drv [0:7]`), None for an
# already-packed signal. Add an entry here before writing a props file
# that needs it.
DEBUG_PORTS = {
    "protocol_cpu_core": {
        "state":                ("logic [2:0]", None),
        "flag":                 ("logic", None),
        "illegal_op_flag":      ("logic", None),
        "call_ret_misuse_flag": ("logic", None),
        "halted":                ("logic", None),
        "pc":                   ("logic [8:0]", None),
        "return_valid":         ("logic", None),
        # Added for agent_core_illegal_opcode_props.v's NOP-behavior
        # property: observed (asserted on), never used to identify the
        # committing instruction.
        "retaddr":              ("logic [8:0]", None),
        "rf_we":                ("logic", None),
        # Added for agent_core_reset_props.v. rf_waddr/rf_wdata are the
        # regfile's literal write-port inputs (ghost "written since
        # reset" tracking); reg_a_sel/reg_b_sel + ra_data/rb_data are
        # its two read ports -- regfile.v's `regs` array lives in a
        # child instance and isn't reachable by a dbg_ assign, so R0-R3
        # are observed through whatever the read ports select.
        # pending_lx_writeback is only ever asserted on.
        "rf_waddr":             ("logic [1:0]", None),
        "rf_wdata":             ("logic [7:0]", None),
        "reg_a_sel":            ("logic [1:0]", None),
        "reg_b_sel":            ("logic [1:0]", None),
        "ra_data":              ("logic [7:0]", None),
        "rb_data":              ("logic [7:0]", None),
        "pending_lx_writeback": ("logic", None),
        # Added for k-induction auxiliary invariants (agent_core_wait /
        # loop_flag / reset props): the latched instruction word, the
        # captured low byte and the first-EXECUTE-cycle marker. Only
        # ever asserted on (ghost == real), never used to identify an
        # instruction.
        "ir":                   ("logic [15:0]", None),
        "ir_lo":                ("logic [7:0]", None),
        "entering_execute":     ("logic", None),
        # Added for agent_core_datapath_props.v's k-induction
        # strengthening: the deferred LOAD/LOADX writeback's destination,
        # asserted equal to the checker's own copy of the Rd field.
        "pending_lx_rd":        ("logic [1:0]", None),
        # Added for agent_core_boot_props.v's k-induction invariants
        # (ghost boot model == real LOAD-mode state). Asserted on only,
        # never used to predict a write, address or echo.
        "boot_addr":            ("logic [9:0]", None),
        "boot_full":            ("logic", None),
        "load_ack":             ("logic", None),
        # Added for ISA v2 (4-entry return stack): the entries below the
        # top (retaddr) and the pending count. Asserted equal to the
        # checker's ghost stack only (agent_core_call_ret_misuse_props.v,
        # agent_core_illegal_opcode_props.v), never used to identify a
        # commit or predict a value.
        "ret_stk1":             ("logic [8:0]", None),
        "ret_stk2":             ("logic [8:0]", None),
        "ret_stk3":             ("logic [8:0]", None),
        "ret_depth":            ("logic [2:0]", None),
        # Added for the two-thread core (docs/threads.md): the commit strobe
        # and the TSTART decode, used ONLY by the single-thread props
        # files' one assume "TSTART never commits" (thread 1 never runs).
        "exec_commit":          ("logic", None),
        "thr_start":            ("logic", None),
        # Added for agent_core_threads_props.v (docs/threads.md): the slot
        # owner, the resume marker, the decoded word, the per-thread
        # arrays (element t = thread t) and the regfile write port's thread
        # bit plus the deferred LOAD/LOADX writeback's tag. Asserted on;
        # `word` is only used to name the committing instruction.
        "cur":                  ("logic", None),
        "resuming":             ("logic", None),
        "word":                 ("logic [15:0]", None),
        "pc_q":                 ("logic [1:0][8:0]", 2),
        "ir_q":                 ("logic [1:0][15:0]", 2),
        "flag_q":               ("logic [1:0]", 2),
        "rs0_q":                ("logic [1:0][8:0]", 2),
        "rs1_q":                ("logic [1:0][8:0]", 2),
        "rs2_q":                ("logic [1:0][8:0]", 2),
        "rs3_q":                ("logic [1:0][8:0]", 2),
        "depth_q":              ("logic [1:0][2:0]", 2),
        "run_q":                ("logic [1:0]", 2),
        "park_q":               ("logic [1:0]", 2),
        "rdy_q":                ("logic [1:0]", 2),
        "met_q":                ("logic [1:0]", 2),
        "end_q":                ("logic [1:0]", 2),
        "rf_wtid":              ("logic", None),
        "pending_lx_tid":       ("logic", None),
    },
    # Added for agent_cycle_counter_timing_props.v's induction-
    # strengthening invariants (ghost model <-> real count), assert-only.
    "cycle_counter": {
        "count": ("logic [23:0]", None),
    },
    # Added for agent_top_pin_contract_props.v: the core->pin_ctrl LOAD
    # flag on top.v's own wire, asserted equal to the checker's pin-only
    # ghost (checks the wiring as well as strengthening induction).
    "tt_um_pankajnair_protocol_emulator": {
        "mode_load": ("logic", None),
    },
    # Added for agent_ser_engine_props.v: `st` reads "engine idle / in
    # flight" (the doc has no pin-visible receive-busy signal); the rest
    # are only ever asserted equal to the checker's spec-derived ghost
    # models (k-induction strengthening), never used to predict a value.
    "ser_engine": {
        "st":          ("logic [2:0]", None),
        "tmr":         ("logic [11:0]", None),
        "cnt":         ("logic [3:0]", None),
        "run":         ("logic [3:0]", None),
        "cur":         ("logic", None),
        "byte_idx":    ("logic [3:0]", None),
        "crc":         ("logic [15:0]", None),
        "eop_cnt":     ("logic [1:0]", None),
        "wait_signal": ("logic", None),
        "wait_kind":   ("logic [1:0]", None),
        "wr_q":        ("logic", None),
        "wr_addr_q":   ("logic [3:0]", None),
        "wr_data_q":   ("logic [7:0]", None),
        "crc_left":    ("logic [4:0]", None),
        "own":         ("logic", None),
        "sh":          ("logic [7:0]", None),
        "rx_last":     ("logic", None),
        "overrun":     ("logic", None),
        "period":      ("logic [11:0]", None),
        "sample":      ("logic [11:0]", None),
        "mode":        ("logic [7:0]", None),
        "stuff_k":     ("logic [3:0]", None),
        "crc_w1":      ("logic [3:0]", None),
        "poly":        ("logic [15:0]", None),
        "crc_start":   ("logic [3:0]", None),
        "crc_ones":    ("logic", None),
    },
    "pin_ctrl": {
        "mode": ("logic [7:0][1:0]", 8),
        "drv":  ("logic [7:0]", 8),
        # Added for agent_pin_ctrl_direction_props.v's k-induction
        # strengthening: asserted equal to the checker's own ghost
        # synchronizer / seen-fall latch (never used to derive an
        # expected value).
        "uio_in_ff1":      ("logic [7:0]", None),
        "uio_in_ff2":      ("logic [7:0]", None),
        "start_prev":      ("logic", None),
        "seen_start_fall": ("logic", None),
    },
}


# Debug ports on a CHILD instance's internal state (yosys's
# read_verilog frontend has no hierarchical references, so the child's
# source is copied with a dbg_<sig> output port added and the parent's
# debug copy threads it out as dbg_<name>).
# {target: {name: (inst, child_module, child_sig, packed_type, n_elems)}}
CHILD_DEBUG_PORTS = {
    # agent_top_pin_contract_props.v's induction strengthening, assert-only
    "tt_um_pankajnair_protocol_emulator": {
        "core_halted":    ("u_core", "protocol_cpu_core", "halted", "logic", None),
        "core_load_ack":  ("u_core", "protocol_cpu_core", "load_ack", "logic", None),
        "pc_seen_fall":   ("u_pin_ctrl", "pin_ctrl", "seen_start_fall", "logic", None),
    },
    "protocol_cpu_core": {
        "rf_regs":   ("u_regfile", "regfile", "regs", "logic [3:0][7:0]", 4),
        "cnt_count": ("u_cycle_counter", "cycle_counter", "count", "logic [23:0]", None),
        # thread 1's countdown (agent_core_threads_props.v, assert-only)
        "cnt_count1": ("u_cycle_counter1", "cycle_counter", "count", "logic [23:0]", None),
    },
}


def generate_child_copies(target_module, used):
    """Scratch copies of each child module used, with dbg_<sig> outputs added.
    Returns {child_module: copy_path}. Never touches src/."""
    by_child = {}
    for name, (inst, child, sig, ty, n) in used.items():
        by_child.setdefault(child, []).append((name, inst, sig, ty, n))
    paths = {}
    for child, entries in by_child.items():
        text = _strip_comments(find_module_file(child).read_text())
        _o, close_idx = _find_port_list_span(text, child)
        # one dbg_<sig> port per child signal, however many instances of
        # the child are observed (e.g. both core cycle_counter instances)
        seen = {}
        for _nm, _i, sig, ty, n in entries:
            seen.setdefault(sig, (ty, n))
        entries = [(None, None, sig, ty, n) for sig, (ty, n) in seen.items()]
        ports = ",\n".join(f"    output {ty} dbg_{sig}" for _nm, _i, sig, ty, _n in entries)
        text = text[:close_idx] + ",\n" + ports + "\n" + text[close_idx:]
        lines = []
        for _nm, _i, sig, _ty, n in entries:
            if n is None:
                lines.append(f"    assign dbg_{sig} = {sig};")
            else:
                lines += [f"    assign dbg_{sig}[{i}] = {sig}[{i}];" for i in range(n)]
        e = text.rindex("endmodule")
        text = text[:e] + "\n".join(lines) + "\n\n" + text[e:]
        SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        out = SCRATCH_DIR / f"{target_module}__{child}_dbgcopy.v"  # distinct from a standalone-target copy
        out.write_text(text)
        paths[child] = out
    return paths


def patch_parent_for_children(path, target_module, used):
    text = path.read_text()
    _o, close_idx = _find_port_list_span(text, target_module)
    ports = ",\n".join(f"    output {ty} dbg_{name}" for name, (_i, _c, _s, ty, _n) in used.items())
    text = text[:close_idx] + ",\n" + ports + "\n" + text[close_idx:]
    for name, (inst, _c, sig, _ty, _n) in used.items():
        m = re.search(r"\b" + re.escape(inst) + r"\s*\(", text)
        if not m:
            raise FormalError(f"instance {inst} not found in {target_module}")
        text = text[:m.end()] + f"\n      .dbg_{sig}(dbg_{name})," + text[m.end():]
    path.write_text(text)


class FormalError(Exception):
    pass


def _strip_comments(text: str) -> str:
    text = re.sub(r"//[^\n]*", "", text)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return text


def _find_matching_paren(text: str, open_idx: int) -> int:
    assert text[open_idx] == "("
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise FormalError(f"unbalanced parens starting at offset {open_idx}")


def _find_port_list_span(text: str, module_name: str) -> tuple[int, int]:
    m = re.search(r"\bmodule\s+" + re.escape(module_name) + r"\b", text)
    if not m:
        raise FormalError(f"module {module_name} not found")
    pos = m.end()
    rest = text[pos:]
    hash_m = re.match(r"\s*#\s*\(", rest)
    if hash_m:
        open_idx = pos + hash_m.end() - 1
        close_idx = _find_matching_paren(text, open_idx)
        pos = close_idx + 1
        rest = text[pos:]
    paren_m = re.match(r"\s*\(", rest)
    if not paren_m:
        raise FormalError(f"module {module_name}: no port list found")
    open_idx = pos + paren_m.end() - 1
    close_idx = _find_matching_paren(text, open_idx)
    return open_idx, close_idx


def _split_top_level_commas(s: str) -> list[str]:
    parts = []
    depth = 0
    cur = []
    for ch in s:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


_PORT_RE = re.compile(
    r"^\s*(input|output|inout)\s+"
    r"(?:(logic|wire|reg)\s+)?"
    r"((?:\[[^\]]*\]\s*)*)"
    r"(\w+)\s*$"
)


def parse_port_decls(port_list_text: str) -> dict[str, str]:
    """Returns {port_name: full_type_string_for_a_wire_decl}. Packed-only
    -- this project's checker files never declare unpacked-array ports,
    unlike the sibling project's rename_unit checker."""
    result = {}
    for entry in _split_top_level_commas(port_list_text):
        m = _PORT_RE.match(entry)
        if not m:
            raise FormalError(f"could not parse port declaration: {entry!r}")
        _direction, _kind, packed, name = m.groups()
        packed = packed.strip()
        type_str = "logic" + (f" {packed}" if packed else "")
        result[name] = type_str
    return result


def find_module_file(module_name: str) -> Path:
    for f in sorted(SRC_DIR.rglob("*.v")):
        if f == ISA_DEFS:
            continue
        if re.search(r"\bmodule\s+" + re.escape(module_name) + r"\b", f.read_text()):
            return f
    raise FormalError(f"no .v file under {SRC_DIR} declares module {module_name}")


def parse_props_file(props_path: Path) -> dict:
    """Returns {'checker_name': str, 'target_module': str, 'ports': {name: type_str}}.
    Target/checker pair comes from the props file's own trailing
    `bind <target> <checker> <inst> (` statement (documentation-only
    for the real run -- see module docstring), same convention as the
    sibling project."""
    text = props_path.read_text()
    stripped = _strip_comments(text)

    bind_m = re.search(r"\bbind\s+(\w+)\s+(\w+)\s+\w+\s*\(", stripped)
    if not bind_m:
        raise FormalError(f"{props_path}: no `bind <target> <checker> <inst> (` statement found")
    target_module, checker_name = bind_m.group(1), bind_m.group(2)

    open_idx, close_idx = _find_port_list_span(stripped, checker_name)
    port_list_text = stripped[open_idx + 1: close_idx]
    ports = parse_port_decls(port_list_text)
    return {"checker_name": checker_name, "target_module": target_module, "ports": ports}


def generate_debug_copy(target_module: str, dbg_ports: dict[str, str]) -> Path:
    """Writes a scratch copy of target_module's real source with extra
    `dbg_<name>` output ports added, each continuously assigned from
    the real internal signal. Never touches src/."""
    src_path = find_module_file(target_module)
    text = _strip_comments(src_path.read_text())

    open_idx, close_idx = _find_port_list_span(text, target_module)

    extra_ports = ",\n".join(
        f"    output {type_str} dbg_{name}" for name, (type_str, _n) in dbg_ports.items()
    )
    new_text = text[:close_idx] + ",\n" + extra_ports + "\n" + text[close_idx:]

    assign_lines = []
    for name, (_type_str, n_elems) in dbg_ports.items():
        if n_elems is None:
            assign_lines.append(f"    assign dbg_{name} = {name};")
        else:
            for i in range(n_elems):
                assign_lines.append(f"    assign dbg_{name}[{i}] = {name}[{i}];")
    assigns = "\n".join(assign_lines)
    endmodule_idx = new_text.rindex("endmodule")
    new_text = new_text[:endmodule_idx] + assigns + "\n\n" + new_text[endmodule_idx:]

    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    out_path = SCRATCH_DIR / f"{target_module}_dbgcopy.v"
    out_path.write_text(new_text)
    return out_path


def generate_wrapper(checker_name: str, target_module: str, ports: dict[str, str],
                      debug_ports: dict[str, str]) -> tuple[Path, str]:
    """Sibling-instantiation wrapper: instantiates the (debug-augmented)
    target module and the checker module as siblings, connecting every
    checker port to a same-named top-level wire. Real ports connect
    straight to the target's own same-named port; debug ports connect
    to the target's added dbg_<name> port. See module docstring for
    why this replaces `bind`."""
    wire_decls = []
    dut_conns = []
    chk_conns = []
    for name, type_str in ports.items():
        wire_decls.append(f"    {type_str} {name};")
        chk_conns.append(f"        .{name}({name})")
        if name in debug_ports:
            dut_conns.append(f"        .dbg_{name}({name})")
        else:
            dut_conns.append(f"        .{name}({name})")

    wrapper_name = f"formal_wrapper_{checker_name}"
    text = (
        f"// AUTO-GENERATED by run_formal.py / vacuity_check.py -- do not edit by hand.\n"
        f"module {wrapper_name};\n"
        + "\n".join(wire_decls) + "\n\n"
        f"    {target_module} u_dut (\n" + ",\n".join(dut_conns) + "\n    );\n\n"
        f"    {checker_name} u_chk (\n" + ",\n".join(chk_conns) + "\n    );\n\n"
        "endmodule\n"
    )

    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    out_path = SCRATCH_DIR / f"{wrapper_name}.v"
    out_path.write_text(text)
    return out_path, wrapper_name


def strip_bind(props_path: Path) -> Path:
    """Scratch copy of the props file without its trailing documentation-
    only `bind` statement. Some yosys builds parse `bind` and ignore it,
    others (the OSS CAD Suite build CI uses) reject it as a syntax error;
    the wrapper never needs it either way."""
    text = props_path.read_text()
    m = re.search(r"^\s*bind\s+\w+\s+\w+\s+\w+\s*\(", text, re.M)
    if not m:
        return props_path
    close = _find_matching_paren(text, text.index("(", m.start()))
    end = text.index(";", close) + 1
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    out_path = SCRATCH_DIR / f"{props_path.stem}_nobind.v"
    out_path.write_text(text[:m.start()] + text[end:])
    return out_path


def build_smt2(props_path: Path) -> tuple[Path, str]:
    """Full pipeline: parse props file, generate debug copy + wrapper,
    drive yosys to produce an SMT2 file. Returns (smt2_path, wrapper_top_name)."""
    info = parse_props_file(props_path)
    target_module = info["target_module"]
    checker_name = info["checker_name"]
    ports = info["ports"]

    debug_ports = DEBUG_PORTS.get(target_module, {})
    used_debug_ports = {n: t for n, t in debug_ports.items() if n in ports}

    child_ports = CHILD_DEBUG_PORTS.get(target_module, {})
    used_child = {n: v for n, v in child_ports.items() if n in ports}

    dbg_copy_path = None
    if used_debug_ports or used_child:
        dbg_copy_path = generate_debug_copy(target_module, used_debug_ports)
    child_copies = {}
    if used_child:
        child_copies = generate_child_copies(target_module, used_child)
        patch_parent_for_children(dbg_copy_path, target_module, used_child)

    all_dbg = dict(used_debug_ports)
    all_dbg.update({n: (v[3], v[4]) for n, v in used_child.items()})
    wrapper_path, wrapper_name = generate_wrapper(checker_name, target_module, ports, all_dbg)

    extra_srcs = []
    for name in EXTRA_SRCS.get(target_module, []):
        p = SRC_DIR / name
        child_mod = next((c for c, cp in child_copies.items() if re.search(r"\bmodule\s+" + c + r"\b", p.read_text())), None)
        extra_srcs.append(child_copies[child_mod] if child_mod else p)
    target_src = dbg_copy_path if dbg_copy_path else find_module_file(target_module)

    all_srcs = [ISA_DEFS] + extra_srcs + [target_src, strip_bind(props_path), wrapper_path]
    smt2_path = SCRATCH_DIR / f"{wrapper_name}.smt2"

    src_args = " ".join(str(p) for p in all_srcs)
    script = (
        f"read_verilog -sv {src_args}; "
        f"hierarchy -top {wrapper_name}; "
        f"prep -flatten; "
        f"async2sync; "
        f"chformal -lower; "
        f"dffunmap; "
        f"write_smt2 -wires {smt2_path}"
    )
    r = subprocess.run(["yosys", "-p", script], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0 or not smt2_path.exists():
        raise FormalError(
            f"yosys failed building {props_path.name}:\n{r.stdout}\n{r.stderr}"
        )
    return smt2_path, wrapper_name


def run_smtbmc(smt2_path: Path, depth: int, cover_mode: bool, induction: bool = False) -> tuple[bool, str]:
    """Returns (status_passed, full_output_text). induction=True runs the
    k-induction step (`-i`): assume every assert holds for `depth`
    consecutive cycles from an ARBITRARY state, prove it holds on the
    next. Together with a passing depth-`depth` BMC base case that proves
    the asserts for all time, not just within the bound."""
    cmd = ["yosys-smtbmc", "-s", "z3", "-t", str(depth)]
    if cover_mode:
        cmd.append("-c")
    elif induction:
        cmd.append("-i")
    else:
        cmd.append("--presat")
    cmd.append(str(smt2_path))
    r = subprocess.run(cmd, capture_output=True, text=True)
    output = r.stdout + r.stderr
    passed = "Status: PASSED" in output
    return passed, output
