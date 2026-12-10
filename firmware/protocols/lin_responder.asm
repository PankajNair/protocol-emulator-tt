; LIN 2.x responder (slave) node, 19200 baud. A protocol the chip wasn't
; designed for, written from the LIN specification after the ISA was
; fixed (docs/writeup.md).
;
; A LIN frame is a header from the commander -- break (>= 13 dominant
; bits), delimiter, sync byte 0x55, protected identifier (6-bit ID plus
; two parity bits) -- then a response of 1-8 data bytes and a checksum,
; sent by whichever node publishes that ID. This node:
;   ID 0x10 (PID 0x50): subscribes -- receives 2 bytes and the enhanced
;     checksum (inverted carry-wrapped sum of PID and data); if it is
;     right, the bytes become this node's data;
;   ID 0x11 (PID 0x11): publishes -- sends its 2 data bytes and the
;     checksum;
;   any other ID: ignored until the next break.
; A break is the line dominant (low) for at least 11 bit times; a data
; byte is never low for more than 9.
;
; Pins: TX = 2 (push-pull, to a LIN transceiver's TXD), RX = 3 (from its
; RXD; the transceiver echoes our own TX back here).

.equ TX, 2
.equ RX, 3
.equ BIT, 2604               ; 19200 baud at 50 MHz
.equ PID_SUB, 0x50
.equ PID_PUB, 0x11
.equ N, 2                    ; data bytes per frame

; data region
.equ DATA, 0                 ; this node's 2 data bytes
.equ STAGE, 4                ; a subscribed frame's bytes until its checksum is checked

        SET  TX, pp, 1
idle:   WAIT RX, 0
        WAIT RX, 1, 28672         ; still low after 11 bits: a break
        BNE  idle                 ; rose earlier: a data bit, not a break
        WAIT RX, 1                ; end of break
        CALL rxbyte               ; sync
        BNE  idle
        CMPI R0, 0x55
        BNE  idle
        CALL rxbyte               ; protected identifier
        BNE  idle
        CMPI R0, PID_SUB
        BEQ  sub
        CMPI R0, PID_PUB
        BEQ  pub
        JMP  idle

; ------------------------------------------------------------------ subscribe
sub:    MOV  R2, R0               ; enhanced checksum starts with the PID
        LDI  R3, STAGE
sl:     CALL rxbyte
        BNE  idle
        STOREX R0, R3
        CALL csum
        ADDI R3, 1
        CMPI R3, STAGE + N
        BNE  sl
        CALL rxbyte               ; checksum
        BNE  idle
        XORI R2, 0xFF
        CMP  R0, R2
        BNE  idle                 ; wrong: drop the frame
        LOAD R0, STAGE
        STORE R0, DATA
        LOAD R0, STAGE + 1
        STORE R0, DATA + 1
        JMP  idle

; ------------------------------------------------------------------ publish
pub:    MOV  R2, R0
        DELAY 1408                ; rxbyte returned mid stop bit: let it end
        LDI  R3, DATA
pl:     LOADX R0, R3
        CALL csum
        CALL txbyte
        ADDI R3, 1
        CMPI R3, DATA + N
        BNE  pl
        MOV  R0, R2
        XORI R0, 0xFF
        CALL txbyte
        JMP  idle

; csum: R2 += R0 with the carry added back in (LIN's checksum sum)
csum:   ADD  R2, R0
        BNE  csum1
        ADDI R2, 1
csum1:  RET

; rxbyte: receive one 8N1 byte into R0. Flag 1: good; 0: no start bit
; within 2 bit times, or a bad stop bit. Uses R1.
rxbyte: WAIT RX, 0, 5120          ; start bit
        BEQ  rxbad                ; timed out
        DELAY 3872                ; to the middle of bit 0 (1.5 bits, less overhead)
        LDI  R1, 8
rxl:    SHIFT R0, R               ; LSB first: each bit enters at the top
        INB  R0, RX, 7
        DELAY 2592                ; BIT less the loop's 4 instructions
        LOOP rxl, R1
        LDI  R1, 0                ; now mid stop bit
        INB  R1, RX, 0
        TEST R1, 0                ; flag = stop bit (1 = good)
        RET
rxbad:  LDI  R1, 0
        TEST R1, 0
        RET

; txbyte: send R0 as one 8N1 byte. Uses R0, R1.
txbyte: SET  TX, 0                ; start bit
        DELAY 2592
        LDI  R1, 8
txl:    OUTB R0, TX, 0
        DELAY 2592
        SHIFT R0, R
        LOOP txl, R1
        SET  TX, 1                ; stop bit
        DELAY 2592
        RET

.data
        .byte 0x00, 0x00          ; DATA
