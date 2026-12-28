# Makefile
# See https://docs.cocotb.org/en/stable/quickstart.html for more info

# defaults
SIM ?= icarus
FST ?= -fst # Use more efficient FST format
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(PWD)/../src
# isa_defs.v first -- core.v/cycle_counter.v/pin_ctrl.v use its
# `define`s via file-order visibility, not `include` (kept in sync
# with info.yaml's source_files; see that file's comment for why).
PROJECT_SOURCES = cpu/isa_defs.v cpu/core.v cpu/regfile.v io/cycle_counter.v io/pin_ctrl.v io/ser_engine.v mem/mem.v top.v

ifneq ($(GATES),yes)

# RTL simulation:
SIM_BUILD				= sim_build/rtl
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))
# SRAM macro: IHP's own behavioral model, not src/'s port-only synthesis
# stub (see src/mem/mem.v header). FUNCTIONAL selects the model's
# zero-delay functional view instead of its timing-check view.
VERILOG_SOURCES += $(PWD)/models/RM_IHPSG13_1P_core_behavioral_bm_bist.v $(PWD)/models/RM_IHPSG13_1P_1024x8_c2_bm_bist.v
COMPILE_ARGS    += -DFUNCTIONAL

else

# Gate level simulation:
SIM_BUILD				= sim_build/gl
COMPILE_ARGS    += -DGL_TEST
COMPILE_ARGS    += -DFUNCTIONAL
COMPILE_ARGS    += -DSIM
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_io/verilog/sg13cmos5l_io.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_stdcell.v

# this gets copied in by the GDS action workflow
VERILOG_SOURCES += $(PWD)/gate_level_netlist.v
# The netlist instantiates the SRAM macro as a cell; simulate it with IHP's model.
VERILOG_SOURCES += $(PWD)/models/RM_IHPSG13_1P_core_behavioral_bm_bist.v $(PWD)/models/RM_IHPSG13_1P_1024x8_c2_bm_bist.v

endif

# Allow sharing configuration between design and testbench via `include`:
COMPILE_ARGS 		+= -I$(SRC_DIR)

ifeq ($(SIM),verilator)
# tb.v's `#1;` (template file, not ours to edit) needs an explicit
# timing mode on newer verilator -- cocotb's own Makefile.sim doesn't
# pass one.
COMPILE_ARGS		+= --timing
endif

# Include the testbench sources. BOARD=yes builds the two-chip board
# testbench (tb_board.v: loopback / chip-to-chip on shared nets) in its
# own build dir; default is the single-chip TinyTapeout tb.v.
ifeq ($(BOARD),yes)
VERILOG_SOURCES += $(PWD)/tb_board.v
TOPLEVEL = tb_board
SIM_BUILD = sim_build/board
else
VERILOG_SOURCES += $(PWD)/tb.v
TOPLEVEL = tb
endif

# List test modules to run, separated by commas and without the .py suffix:
# test: directed RTL tests; test_uart / test_ws2812 / test_spi_target / test_onewire / test_ps2_host / test_swd / test_jtag / test_ser / test_usb_kbd:
# end-to-end protocol firmware on the RTL against independent models;
# test_host_loader: the demo-board host library (firmware/host/) on the RTL
COCOTB_TEST_MODULES = test,test_threads,test_i2c_uart_bridge,test_uart,test_ws2812,test_spi_target,test_onewire,test_ps2_host,test_swd,test_jtag,test_ser,test_usb_kbd,test_host_loader

# include cocotb's make rules to take care of the simulator setup
include $(shell cocotb-config --makefiles)/Makefile.sim

# Randomized differential testing against golden_model.py -- see
# test_random.py's own header. `make random` runs the default SEEDS;
# override via e.g. `make random SEEDS=200 SIM=verilator`. Purely
# additive -- default `make` (no target) is unchanged, still just the
# directed tests in test.py.
.PHONY: random
random:
	$(MAKE) COCOTB_TEST_MODULES=test_random

# Two hardware threads (docs/threads.md): random two-thread programs, every
# commit replayed on golden_threads.py in the RTL's order.
.PHONY: threads
threads:
	$(MAKE) COCOTB_TEST_MODULES=test_random_threads

# Spec-only conformance suite (spec_tests/, written by the spec-conformance
# agent from docs/ alone, never from the RTL; docs/VAL.md section 21).
.PHONY: spec
spec:
	PYTHONPATH=$(CURDIR)/../spec_tests:$(PYTHONPATH) $(MAKE) COCOTB_TEST_MODULES=test_spec_conformance

# Board-level tests (tb_board.v): two chips on shared nets.
.PHONY: board
board:
	$(MAKE) BOARD=yes COCOTB_TEST_MODULES=test_board,test_uart_selftest,test_uart_link,test_i2c,test_spi

# Protocol tests too slow for the default suite (which the mutation gate
# reruns once per mutant): NEC IR simulates a 68 ms frame, CAN transmit
# and receive several 50 kbit/s frames each, ~1 minute apiece. Run once per sign-off as its
# own gate.
.PHONY: slow
slow:
	$(MAKE) COCOTB_TEST_MODULES=test_nec_ir,test_can,test_can_rx,test_can_rx_engine,test_i2c_target,test_lin_responder,test_modbus_server,test_sd_spi,test_hdmi_cec,test_usb_i2c
