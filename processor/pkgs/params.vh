/* params_pkg.sv
 * 
 * Purpose:
 *  Contains all the parameters for the processor design
 */
// Additional Parameters // ===============================
// Widths
parameter int ADDR_W  = 16;
parameter int LOCAL_W = 12;
parameter int DATA_W  = 256;
parameter int INSTR_W = 32;

// Decode IDs
parameter DRAM = 3'd0;  // MainMem
parameter DROM = 3'd1;  // InstrMem
parameter DMAT = 3'd2;  // MatrixAlu
parameter DINT = 3'd3;  // IntAlu
parameter DREG = 3'd4;  // Registers
parameter DEXE = 3'd5;  // Execute
parameter DNON = 3'd7;  // None
// ==============================================================

// Module adresses
parameter MainMem = 0;
parameter InstrMem = 1;
parameter MatrixAlu = 2;
parameter IntAlu = 3;
parameter Registers = 4;
parameter Execute = 5;
parameter None = 6; // Represents no module

// Alu Register setup // same register sequence for both ALU's 
parameter AluStatusIn = 0;
parameter AluStatusOut = 1;
parameter ALU_Source1 = 2;
parameter ALU_Source2 = 3;
parameter ALU_Result = 4;
parameter Overflow_err = 5;

// Opcodes
parameter MMult1 = 0;
parameter MMult2 = 1;
parameter MMult3 = 2;
parameter MAdd = 3;
parameter MSub = 4;
parameter MTranspose = 5;
parameter MScale = 6;
parameter MScaleImm = 7;
parameter Iadd = 8'h10;
parameter Isub = 8'h11;
parameter Imult = 8'h12;
parameter Idiv = 8'h13;
parameter BNE = 8'h20;
parameter BEQ = 8'h21;
parameter BLT = 8'h22;
parameter BGT = 8'h23;

// Instructions
// add the data at location 0 to the data at location 1 and place result in location 2
parameter Instruct1 = 32'h 03_02_00_01; // Add first matrix to second matrix store in memory
parameter Instruct2 = 32'h 06_03_00_0a; // Scale matrix 1 by whats in location A store in memory
parameter Instruct3 = 32'h 10_80_0a_0b; // Add 16 bit numbers in location a to b store in temp register
parameter Instruct4 = 32'h 04_04_03_00; // Subtract the first matrix from the result in step 2 and store the result somewhere else in memory. 
parameter Instruct5 = 32'h 22_01_04_03; // If mem04 < mem03 goto 7 (Step 7 would be the next step)

parameter Instruct6 = 32'h 05_05_02_00; // Transpose the result from step 1 store in memory
parameter Instruct7 = 32'h 21_81_08_05; // If mem 4 !- mem 8 goto step 6 

parameter Instruct8 = 32'h 07_81_03_08; // ScaleImm the result in step 2 by the result from step 3 store in a matrix register
parameter Instruct9 = 32'h 00_06_04_05; // Multiply the result from step 4 by the result in step 5, store in memory. 4x4 * 4x4

parameter Instruct10 = 32'h 12_0a_01_00; // Multiply the integer value in memory location 0 to location 1. Store it in memory location 0x0A
parameter Instruct11 = 32'h 11_82_0a_01; // Subtract the integer value in memory location 01 from memory location 0x0A and store it in a register
parameter Instruct12 = 32'h 13_0c_82_0a; // Divide the result from step 8 by the result in step 9  and store it in location 0x0B
parameter Instruct13 = 32'h FF_00_00_00; // Stop