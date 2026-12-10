; I2C target (the chip as the peripheral, 7-bit address 0x42): an
; 8-register device. A write's first data byte sets the register pointer
; (mod 8); each further byte is written to the register it points at,
; and the pointer moves on (wrapping 7 -> 0). A read returns the
; registers from the pointer on, the same way. Repeated START and STOP
; are recognised at any byte boundary; other addresses are ignored (no
; ACK). 100 and 400 kHz.
;
; Pins: SDA = 0, SCL = 1, both open-drain (external pull-ups).
;
; I2C needs two pins watched at once only where a START or STOP may
; come: while SCL is high in the first bit of a byte. There a short loop
; polls both, SDA before SCL (8 instructions, 24 cycles a pass; SCL is
; high at least 30 cycles at 400 kHz). Elsewhere one WAIT on SCL does. Whenever the
; firmware needs time -- after the 8th bit of a byte, to decide the ACK,
; store, or fetch the next byte -- it stretches the clock (holds SCL
; low), which I2C allows, so no step races the controller. Data goes on
; SDA only while SCL is low, at least 15 cycles (300 ns) before the
; target releases SCL.

.equ SDA, 0
.equ SCL, 1
.equ ADDR7, 0x42
.equ TSU, 12                ; SDA set-up before releasing SCL: 3 + 12 cycles

; data region
.equ REG, 0                 ; registers 0-7
.equ PTR, 8                 ; register pointer

        SET  SDA, od, 1
        SET  SCL, od, 1

; ------------------------------------------------------------------ START
idle:   WAIT SDA, 1
        WAIT SDA, 0               ; SDA falls ...
        LDI  R1, 0
        INB  R1, SCL, 0
        TEST R1, 0
        BNE  idle                 ; ... with SCL low: data, not a START
start:  CALL rbs                  ; address byte (SCL stretched on return)
        TEST R3, 0                ; R3 = 1: repeated START
        BEQ  start
        TEST R3, 1                ; R3 = 2: STOP
        BEQ  idle
        LDI  R1, ADDR7 * 2
        CMP  R0, R1
        BEQ  wr
        LDI  R1, ADDR7 * 2 + 1
        CMP  R0, R1
        BEQ  rd
        SET  SCL, 1               ; not us: no ACK
        JMP  idle

; ------------------------------------------------------------------ write
wr:     CALL ack
        CALL rby                  ; register pointer
        TEST R3, 0                ; R3 = 1: repeated START
        BEQ  start
        TEST R3, 1                ; R3 = 2: STOP
        BEQ  idle
        SHIFT R0, L               ; mod 8
        SHIFT R0, L
        SHIFT R0, L
        SHIFT R0, L
        SHIFT R0, L
        SHIFT R0, R
        SHIFT R0, R
        SHIFT R0, R
        SHIFT R0, R
        SHIFT R0, R
        STORE R0, PTR
wnext:  CALL ack
        CALL rby
        TEST R3, 0                ; R3 = 1: repeated START
        BEQ  start
        TEST R3, 1                ; R3 = 2: STOP
        BEQ  idle
        LOAD R1, PTR              ; REG[PTR] = R0 (v1 idiom; v2 has STOREX)
        LDI  R2, 0
        CMP  R1, R2
        BNE  w1
        STORE R0, REG+0
w1:     LDI  R2, 1
        CMP  R1, R2
        BNE  w2
        STORE R0, REG+1
w2:     LDI  R2, 2
        CMP  R1, R2
        BNE  w3
        STORE R0, REG+2
w3:     LDI  R2, 3
        CMP  R1, R2
        BNE  w4
        STORE R0, REG+3
w4:     LDI  R2, 4
        CMP  R1, R2
        BNE  w5
        STORE R0, REG+4
w5:     LDI  R2, 5
        CMP  R1, R2
        BNE  w6
        STORE R0, REG+5
w6:     LDI  R2, 6
        CMP  R1, R2
        BNE  w7
        STORE R0, REG+6
w7:     LDI  R2, 7
        CMP  R1, R2
        BNE  w8
        STORE R0, REG+7
w8:     CALL inc
        JMP  wnext

; ------------------------------------------------------------------ read
rd:     CALL ack
rnext:  LOAD R1, PTR
        LOADX R0, R1
        CALL inc
        CALL tbyte
        TEST R3, 0
        BEQ  rnext                ; ACK: the controller wants more
        SET  SCL, 1               ; NACK: done; STOP or a repeated START
        JMP  idle

; ------------------------------------------------------------------ subroutines
; inc: PTR = (PTR + 1) mod 8
inc:    LOAD R1, PTR
        LDI  R2, 1
        ADD  R1, R2
        LDI  R2, 8
        CMP  R1, R2
        BNE  inc1
        LDI  R1, 0
inc1:   STORE R1, PTR
        RET

; ack: with SCL stretched after a byte: ACK it, run the 9th clock,
; stretch again, release SDA.
ack:    SET  SDA, 0
        DELAY TSU
        SET  SCL, 1
        WAIT SCL, 1
        WAIT SCL, 0
        SET  SCL, 0
        SET  SDA, 1
        RET

; rbs / rby: receive a byte into R0, MSB first. rbs: right after a START
; (SCL still high); rby: with SCL low, possibly stretched by us. In the
; first bit, SDA moving while SCL is high is a repeated START (falls,
; R3 = 1) or a STOP (rises, R3 = 2). Otherwise R3 = 0 and on return
; SCL is low after the 8th bit, stretched.
rbs:    WAIT SCL, 0
rby:    SET  SCL, 1
        WAIT SCL, 1
        LDI  R0, 0
        INB  R0, SDA, 0           ; bit 7
fbw:    LDI  R1, 0                ; SDA first, then SCL: a change seen
        INB  R1, SDA, 0           ; with SCL still high after it happened
        LDI  R2, 0                ; while SCL was high (the controller
        INB  R2, SCL, 0           ; moves SDA right after SCL falls)
        TEST R2, 0
        BNE  fbd                  ; SCL fell: the bit is over
        CMP  R1, R0
        BEQ  fbw
        TEST R1, 0
        BEQ  rbstop               ; SDA rose: STOP
        LDI  R3, 1                ; SDA fell: repeated START
        RET
rbstop: LDI  R3, 2
        RET
fbd:    LDI  R2, 7
rbl:    WAIT SCL, 1
        SHIFT R0, L
        INB  R0, SDA, 0
        WAIT SCL, 0
        LOOP rbl, R2
        SET  SCL, 0               ; stretch
        LDI  R3, 0
        RET

; tbyte: send R0, MSB first, starting with SCL stretched by us; then
; read the controller's ACK. R3 = 1 ACK (more wanted), 0 NACK; on
; return SCL is low after the 9th clock, stretched.
tbyte:  LDI  R2, 8
tbl:    OUTB R0, SDA, 7
        SHIFT R0, L
        DELAY TSU - 3
        SET  SCL, 1
        WAIT SCL, 1
        WAIT SCL, 0
        LOOP tbl, R2
        SET  SDA, 1               ; the controller's ACK bit
        WAIT SCL, 1
        LDI  R3, 1
        INB  R3, SDA, 0           ; 0 = ACK
        LDI  R1, 1
        XOR  R3, R1               ; 1 = ACK
        WAIT SCL, 0
        SET  SCL, 0
        RET

.data
        .byte 0xA5, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00   ; REG 0-7
        .byte 0                                                ; PTR
