`default_nettype none
`timescale 1ns/1ns
/* fsm.sv
 * Purpose:
 *  Controls the sequencing of instruction execution through fetch, decode,
 *  execute, and write-back phases
 *
 * Functions:
 * - Manage instruction life cycles
 * - Control PC updates, memory accesses, and ALU operations
 * - Stall execution for multi-cycle operations
 * - Halt execution on `STOP` instruction
 *
 * Modules:
 * - Execution: Central execution control module
 *
 *
 * FSM was experiencing bugs so I decided to split work into stages to
 * both reset the FSM status and control what happens downstream as more
 * complexity is added:
 * =========================================================================
 * Stage 0:
 * The Initial Skeleton of the FSM
 * =========================================================================
 * Stage 1:
 * The FSM is expanded into a nested state machine with wait states
 * =========================================================================
 * Stage 2:
 * WRITEBACK is expanded into a sub-FSM: ALU dispatch, result read-back,
 * register and memory writes, and branch evaluation
 * =========================================================================
 *
 * Notes:
 * - All control decisions originate here.
 * - Datapath modules perform no autonomous control.
 * - Dataout is driven only while bus_drive is high (ALU and memory writes).
 */

/* Execution
 * Purpose:
 *  Central execution control module
 *
 * Inputs:
 * - clk: Clock signal
 * - address: 16-bit address bus
 * - nRead: Read signal
 * - nWrite: Write signal
 * - nReset: Reset signal
 *
 * Outputs:
 * - Dataout: Data bus
 */
//`include "params.vh"
module Execution (
   input logic Clk,
   inout tri [DATA_W-1:0] Dataout,
   output logic [ADDR_W-1:0] address,
   output logic nRead,
   output logic nWrite,
   input logic nReset
);
   // Internal Registers
   // 4 × 256-bit general purpose registers
   logic [DATA_W-1:0] InternalReg [3:0];

   /* Bus Drive (Stage 2)
    * bus_out holds the word the FSM puts on the DataBus.
    * bus_drive enables the tristate; it is only high during write cycles,
    * so memory and the ALUs can drive the bus during read cycles.
    */
   logic [DATA_W-1:0] bus_out;
   logic bus_drive;
   assign Dataout = bus_drive ? bus_out : 'z;

   // Program Counter
   logic [ADDR_W-1:0] pc_curr, pc_next, pc_inc;
   logic pc_we;
   PC u_pc (
      .clk (Clk),
      .rst (~nReset),
      .pc_we (pc_we),
      .pc_next(pc_next),
      .pc_curr(pc_curr),
      .pc_inc (pc_inc)
   );

   /* Address Decode
    * rd/wr inputs are active-high inside Decode
    * nRead/nWrite are active-low on the bus
    * Inverted for Decode
    */
   logic hit;
   logic [2:0] did;
   Decode u_dec (
      .rd (~nRead),
      .wr (~nWrite),
      .addr(address),
      .hit (hit),
      .did (did)
   );

   // Fetch
   logic [INSTR_W-1:0] instr;
   logic fetch_valid;
   logic fetch_rd;
   logic [ADDR_W-1:0] fetch_addr;  // Latched from fetch
   Fetch u_fetch (
      .clk (Clk),
      .rst (~nReset),
      .hold (1'b0),
      .flush (1'b0),
      .pc_curr (pc_curr),
      .hit (hit),
      .did (did),
      .drom_data(Dataout[INSTR_W-1:0]),
      .addr (fetch_addr),
      .rd (fetch_rd),
      .instr (instr),
      .valid (fetch_valid)
   );

   /*
    * Encoding: opcode[31:24] | dest[23:16] | src1[15:8] | src2[7:0]
    * MSB of dest/src1/src2: 
    *   1 = InternalReg 
    *   0 = main memory word index
    */
   logic [7:0] opcode, dest, src1, src2;
   assign opcode = instr[31:24];
   assign dest = instr[23:16];
   assign src1 = instr[15:8];
   assign src2 = instr[7:0];

   /* FSM State Encoding
   * RESET: Reset the processor
   * FETCH: Fetch the next instruction
   * DECODE: Decode the instruction
   * EXECUTE: Execute the instruction
   * WRITEBACK: Write the result to the destination register
   * HALT: Halt the processor
   */
   typedef enum logic [2:0] {
      RESET,
      FETCH,
      DECODE,
      EXECUTE,
      WRITEBACK,
      HALT
   } state_t;
   state_t state;

   /* Sub-states used only while state is in EXECUTE
   *
   * Memory read sequence:
   *   EX_IDLE: Issues address and nRead for src1
   *   EX_WAIT1: Holds MainMemory to latch MemToOutput for src1
   *   EX_READ1: Samples src1 from Dataout, then issues address for src2
   *   EX_WAIT2: Holds MainMemory to latch MemToOutput for src2
   *   EX_READ2: Samples src2 from Dataout
   *   EX_READY: Both operands are in temp1 / temp2
   *
   * Every memory read sequence has a corresponding EX_WAIT state to allow for
   * latching MemToOutput
   */
   typedef enum logic [2:0] {
      EX_IDLE,
      EX_WAIT1,
      EX_READ1,
      EX_WAIT2,
      EX_READ2,
      EX_READY
   } ex_state_t;
   ex_state_t ex_state;

   /* Sub-states used only while state is in WRITEBACK (Stage 2)
   *
   * ALU dispatch (one bus write per cycle; the ALUs latch on the negedge):
   *   WB_DISPATCH:  Branches skip to WB_PC_ADV (br_taken picks the target). Otherwise write opcode to offset 0
   *   WB_ALU_S1:    Write temp1 to offset 2 (ALU_Source1)
   *   WB_ALU_S2:    Write temp2 to offset 3 (ALU_Source2)
   *   WB_ALU_TRIG:  Write to offset 4 (ALU_Result); the ALU computes on the next negedge
   *   WB_ALU_WAIT:  Release the bus, read offset 4; the ALU drives its result
   *   WB_ALU_READ:  Sample the result into InternalReg (register dest),
   *                 or into bus_out and start a memory write (memory dest)
   *   WB_MEM_WRITE: MainMemory latches bus_out on this edge; release the bus
   *   WB_PC_ADV:    Load the next PC and point the address at the next instruction
   */
   typedef enum logic [2:0] {
      WB_DISPATCH,
      WB_ALU_S1,
      WB_ALU_S2,
      WB_ALU_TRIG,
      WB_ALU_WAIT,
      WB_ALU_READ,
      WB_MEM_WRITE,
      WB_PC_ADV
   } wb_state_t;
   wb_state_t wb_state;

   // ALU select: opcodes 1xh go to the Integer ALU, everything else to the Matrix ALU
   logic [3:0] alu_id;
   assign alu_id = (opcode[7:4] == 4'h1) ? IntAlu[3:0] : MatrixAlu[3:0];

   // Branch opcodes are 2xh
   logic is_branch;
   assign is_branch = (opcode[7:4] == 4'h2);

   /* Branch evaluation (Stage 2c)
    * Operands are already resolved into temp1 (src1) and temp2 (src2).
    * BEQ/BNE compare the full 256-bit words; BLT/BGT compare the signed LSW [15:0].
    * dest holds the offset in sign-magnitude: dest[7] = 1 means backwards.
    * Target = current PC +/- dest[6:0] (81h from instruction 6 lands on instruction 5).
    */
   logic br_taken;
   assign br_taken = (opcode == BEQ) ? (temp1 == temp2) :
                     (opcode == BNE) ? (temp1 != temp2) :
                     (opcode == BLT) ? ($signed(temp1[15:0]) < $signed(temp2[15:0])) :
                     (opcode == BGT) ? ($signed(temp1[15:0]) > $signed(temp2[15:0])) :
                     1'b0;

   logic [ADDR_W-1:0] br_target;
   assign br_target = dest[7] ? (pc_curr - {{(ADDR_W-7){1'b0}}, dest[6:0]})
                              : (pc_curr + {{(ADDR_W-7){1'b0}}, dest[6:0]});

   // Next instruction index: the branch target if taken, otherwise PC + 1
   logic [ADDR_W-1:0] pc_after;
   assign pc_after = (is_branch && br_taken) ? br_target : pc_inc;

   // Temporary values
   logic [DATA_W-1:0] temp1;
   logic [DATA_W-1:0] temp2;

   // Main sequential block
   always_ff @(posedge Clk or negedge nReset) begin
      if (!nReset) begin
            // Set up initial state
            state <= RESET;
            ex_state <= EX_IDLE;
            nRead <= 1'b1;
            nWrite <= 1'b1;
            pc_we <= 1'b0;
            pc_next <= '0;
            address <= '0;
            temp1 <= '0;
            temp2 <= '0;
            wb_state <= WB_DISPATCH;
            bus_out <= '0;
            bus_drive <= 1'b0;

            // Zero internal registers
            InternalReg[0] <= '0;
            InternalReg[1] <= '0;
            InternalReg[2] <= '0;
            InternalReg[3] <= '0;
      end else begin
            case (state)
               RESET: begin  // Point the bus at instruction memory
                  state <= FETCH;
                  address <= 16'h1000;  // Instruction memory starts at 0x1000
                  nRead <= 1'b0;
               end
               FETCH: begin  // Hold until Fetch sub-module asserts fetch_valid
                  pc_we <= 1'b0;
                  if (fetch_valid) begin
                        state <= DECODE;
                  end
               end
               DECODE: begin // Decode the instruction
                  nRead <= 1'b1;   // Release bus
                  ex_state <= EX_IDLE;
                  wb_state <= WB_DISPATCH;
                  if (opcode == 8'hFF) begin
                        state <= HALT;
                  end else begin
                        state <= EXECUTE;
                  end
               end
               EXECUTE: begin   // Execute the instruction
                     case (ex_state)
                        EX_IDLE: begin
                           if (src1[7]) begin  // If in register: latch immediately and jump to EX_READ1 to start on src2 
                                 temp1 <= InternalReg[src1[1:0]];
                              ex_state <= EX_READ1;
                           end else begin   // If in memory: issue the read and advance to EX_WAIT1
                                 address <= {{(ADDR_W-LOCAL_W){1'b0}}, {(LOCAL_W-7){1'b0}}, src1[6:0]};
                                 nRead <= 1'b0;
                              ex_state <= EX_WAIT1;
                           end
                        end
                        EX_WAIT1: begin   // Hold while MainMemory latches MemToOutput for src1
                           ex_state <= EX_READ1;
                        end
                        EX_READ1: begin   // Samples src1 from Dataout
                           if (!src1[7]) begin  // If src1 is in memory
                              temp1 <= Dataout;
                              nRead <= 1'b1;   // release bus before next read
                           end
                           if (opcode == MScaleImm) begin   // src2 is the immediate itself, no read
                              temp2 <= {{(DATA_W-8){1'b0}}, src2};
                              ex_state <= EX_READY;
                           end else if (src2[7]) begin   // If in register: begin src2 resolution
                              temp2 <= InternalReg[src2[1:0]];
                              ex_state <= EX_READY;   // Skip wait
                           end else begin   // If in memory: issue the read and advance to EX_WAIT2
                              // address = {4'h0, 12'b word_index}
                              address <= {{(ADDR_W-LOCAL_W){1'b0}}, {(LOCAL_W-7){1'b0}}, src2[6:0]};
                              nRead <= 1'b0;
                              ex_state <= EX_WAIT2;
                           end
                        end
                        EX_WAIT2: begin   // Hold while MainMemory latches MemToOutput for src2
                           ex_state <= EX_READ2;
                        end
                        EX_READ2: begin   // Sample src2 from bus
                           temp2 <= Dataout;
                           nRead <= 1'b1;
                           ex_state <= EX_READY;
                        end
                        EX_READY: begin   // Both operands are in temp1 / temp2
                           state <= WRITEBACK;
                           ex_state <= EX_IDLE;
                        end

                        default: begin
                           ex_state <= EX_IDLE;
                        end
                  endcase
               end
               WRITEBACK: begin  // Dispatch to an ALU, collect the result, advance the PC
                  case (wb_state)
                     WB_DISPATCH: begin   // Branches have no ALU work: br_taken is decided from temp1/temp2
                        if (is_branch) begin
                           wb_state <= WB_PC_ADV;
                        end else begin    // Write opcode to AluStatusIn (offset 0)
                           address <= {alu_id, AluStatusIn[LOCAL_W-1:0]};
                           bus_out <= {{(DATA_W-8){1'b0}}, opcode};
                           bus_drive <= 1'b1;
                           nWrite <= 1'b0;
                           wb_state <= WB_ALU_S1;
                        end
                     end
                     WB_ALU_S1: begin   // Write temp1 to ALU_Source1 (offset 2)
                        address <= {alu_id, ALU_Source1[LOCAL_W-1:0]};
                        bus_out <= temp1;
                        wb_state <= WB_ALU_S2;
                     end
                     WB_ALU_S2: begin   // Write temp2 to ALU_Source2 (offset 3)
                        address <= {alu_id, ALU_Source2[LOCAL_W-1:0]};
                        bus_out <= temp2;
                        wb_state <= WB_ALU_TRIG;
                     end
                     WB_ALU_TRIG: begin   // Write to ALU_Result (offset 4): ALU computes on the negedge
                        address <= {alu_id, ALU_Result[LOCAL_W-1:0]};
                        bus_out <= '0;
                        wb_state <= WB_ALU_WAIT;
                     end
                     WB_ALU_WAIT: begin   // Release the bus and read ALU_Result
                        bus_drive <= 1'b0;
                        nWrite <= 1'b1;
                        nRead <= 1'b0;
                        wb_state <= WB_ALU_READ;
                     end
                     WB_ALU_READ: begin   // ALU is driving its result: sample it
                        nRead <= 1'b1;
                        if (dest[7]) begin   // Register destination
                           InternalReg[dest[1:0]] <= Dataout;
                           wb_state <= WB_PC_ADV;
                        end else begin       // Memory destination: drive the result straight back out
                           // address = {4'h0, 12'b word_index}
                           address <= {{(ADDR_W-LOCAL_W){1'b0}}, {(LOCAL_W-7){1'b0}}, dest[6:0]};
                           bus_out <= Dataout;
                           bus_drive <= 1'b1;
                           nWrite <= 1'b0;
                           wb_state <= WB_MEM_WRITE;
                        end
                     end
                     WB_MEM_WRITE: begin   // MainMemory latched the result on this edge: release the bus
                        bus_drive <= 1'b0;
                        nWrite <= 1'b1;
                        wb_state <= WB_PC_ADV;
                     end
                     WB_PC_ADV: begin   // Point at the next instruction (branch target or PC + 1)
                        pc_next <= pc_after;
                        pc_we <= 1'b1;
                        state <= FETCH;
                        nRead <= 1'b0;
                        // InstrMem = 1, so upper nibble of address = 4'h1
                        address <= {InstrMem[3:0], pc_after[LOCAL_W-1:0]};
                        wb_state <= WB_DISPATCH;
                     end
                     default: begin
                        wb_state <= WB_DISPATCH;
                     end
                  endcase
               end
               HALT: begin // Halt the processor
                  nRead <= 1'b1;
                  nWrite <= 1'b1;
                  bus_drive <= 1'b0;
               end
               default: begin
                  state <= FETCH;
               end
            endcase
      end
   end
endmodule
`default_nettype wire