DIR ?= .
DATA ?= .

.DEFAULT_GOAL := help

.PHONY:
	tex tex.open tex.clean
	verilog verilog.clean verilog.sim

#####################################################################
# Project Commands
#####################################################################
# Help
help:
	@echo "Verilog Configuration"
	$(MAKE) -C processor -f verilog.mk

# Verilog
verilog:
	$(MAKE) -C processor -f verilog.mk all
verilog.clean:
	$(MAKE) -C processor -f verilog.mk clean

# Simulation
verilog.sim:
	gtkwave processor/build/sim/$(DATA).vcd

# Block diagram of every module (open docs/blockmap.html in a browser)
.PHONY: diagram
diagram:
	python3 tools/blockmap.py . -o docs/blockmap.html --name Processor
