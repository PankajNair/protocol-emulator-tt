; I2C-to-UART bridge on the two hardware threads (docs/threads.md).
;
; Thread 1 is an I2C target at 0x42, the 8-register device of
; i2c_target.asm rewritten with ISA v2 (STOREX instead of a 32-instruction
; compare chain, ANDI for "mod 8"). Every data byte a controller writes
; is stored in its register as before AND appended to a 16-byte ring
; buffer in data memory. Thread 0 is a UART transmitter (8N1, 57600 baud)
; that sends each byte from the ring as soon as it is there. Both run at
; once: a write over I2C appears on the UART while the I2C bus keeps
; going.
;
; Pins: SDA = 0, SCL = 1 (open-drain, external pull-ups); UART TX = 2.
;
; Timing with two threads: the I2C thread spends almost all its time
; parked in a WAIT on SCL, so the UART thread runs nearly alone; when
; both are busy each instruction takes 6 cycles instead of 3. The UART
; bit loop is 5 instructions, so a bit can stretch by 15 cycles plus 4
; for each of its two DELAYs to resume: 23 of 868 (2.6%). I2C
; stretches the clock whenever it needs time, so it is unaffected.
; Ring overflow is not handled: a controller writing more than 15 bytes
; faster than 57600 baud drains them (about 1 byte per 2 I2C bytes at
; 100 kHz) overwrites the oldest.

.equ SDA, 0
.equ SCL, 1
.equ TX, 2
.equ ADDR7, 0x42
.equ TSU, 12                ; SDA set-up before releasing SCL: 3 + 12 cycles
.equ BAUD_CYCLES, 868       ; 57600 baud at 50 MHz
.equ N_START, BAUD_CYCLES - 9
.equ N_DATA,  BAUD_CYCLES - 12
.equ N_STOP,  BAUD_CYCLES - 6
; DELAY is exact only up to 511, so each wait is 511 + the rest (the
; second DELAY's own 3 cycles come off the rest)
.equ D1, 511

; data region (shared by both threads)
.equ REG, 0                 ; registers 0-7
.equ PTR, 8                 ; register pointer
.equ HEAD, 9                ; ring: next slot the I2C thread writes (16-31)
.equ TAIL, 10               ; ring: next slot the UART thread reads (16-31)
.equ RING, 16

; ================================================================ thread 0
        SET  TX, pp, 1
        SET  SDA, od, 1
        SET  SCL, od, 1
        TSTART i2c
uidle:  LOAD R2, TAIL
        LOAD R1, HEAD
        CMP  R1, R2
        BNE  usend
        DELAY 200                 ; nothing to send: park, leave the slots to I2C
        JMP  uidle
usend:  LOADX R0, R2
        ADDI R2, 1                ; TAIL = 16 + (TAIL + 1) mod 16
        ANDI R2, 0x0F
        ORI  R2, RING
        STORE R2, TAIL
        SET  TX, 0                ; start bit
        DELAY D1
        DELAY N_START - D1 - 3
        LDI  R1, 8
ubit:   OUTB R0, TX, 0            ; LSB first
        DELAY D1
        DELAY N_DATA - D1 - 3
        SHIFT R0, R
        LOOP ubit, R1
        SET  TX, 1                ; stop bit
        DELAY D1
        DELAY N_STOP - D1 - 3
        JMP  uidle

; ================================================================ thread 1
i2c:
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
        CMPI R0, ADDR7 * 2
        BEQ  wr
        CMPI R0, ADDR7 * 2 + 1
        BEQ  rd
        SET  SCL, 1               ; not us: no ACK
        JMP  idle

wr:     CALL ack
        CALL rby                  ; register pointer
        TEST R3, 0
        BEQ  start
        TEST R3, 1
        BEQ  idle
        ANDI R0, 7
        STORE R0, PTR
wnext:  CALL ack
        CALL rby
        TEST R3, 0
        BEQ  start
        TEST R3, 1
        BEQ  idle
        LOAD R1, PTR
        STOREX R0, R1             ; REG[PTR] = byte
        LOAD R1, HEAD             ; RING[HEAD] = byte
        STOREX R0, R1
        ADDI R1, 1                ; HEAD = 16 + (HEAD + 1) mod 16
        ANDI R1, 0x0F
        ORI  R1, RING
        STORE R1, HEAD
        CALL inc
        JMP  wnext

rd:     CALL ack
rnext:  LOAD R1, PTR
        LOADX R0, R1
        CALL inc
        CALL tbyte
        TEST R3, 0
        BEQ  rnext                ; ACK: the controller wants more
        SET  SCL, 1               ; NACK: done; STOP or a repeated START
        JMP  idle

; inc: PTR = (PTR + 1) mod 8
inc:    LOAD R1, PTR
        ADDI R1, 1
        ANDI R1, 7
        STORE R1, PTR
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

; rbs / rby: receive a byte into R0, MSB first (as i2c_target.asm).
; R3 = 1 repeated START, 2 STOP, 0 a byte (SCL then stretched).
rbs:    WAIT SCL, 0
rby:    SET  SCL, 1
        WAIT SCL, 1
        LDI  R0, 0
        INB  R0, SDA, 0           ; bit 7
fbw:    LDI  R1, 0                ; SDA first, then SCL
        INB  R1, SDA, 0
        LDI  R2, 0
        INB  R2, SCL, 0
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
; read the controller's ACK into R3 (1 = ACK).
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
        XORI R3, 1                ; 1 = ACK
        WAIT SCL, 0
        SET  SCL, 0
        RET

.data
        .byte 0xA5, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00   ; REG 0-7
        .byte 0                                                ; PTR
        .byte RING, RING                                       ; HEAD, TAIL
