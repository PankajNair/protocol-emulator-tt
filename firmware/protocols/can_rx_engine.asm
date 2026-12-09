; CAN 2.0A receiver at 500 kbit/s on the serial engine: receives standard
; data frames, checks stuffing, CRC-15 and frame form, ACKs good frames,
; and hands each one to the host -- the same job and host protocol as
; can_rx.asm, ten times faster. TX = pin 0 to a CAN transceiver's TXD
; (used only to drive ACK), RX = pin 1 from its RXD.
;
; The engine (docs/serial_engine.md) does the bit level: 100 clocks a
; bit, resync on every edge, destuffing (K = 5) and the CRC-15. It
; delivers the frame as bytes, LSB first, from SOF on; the fields are
; not byte aligned (SOF, ID 11, RTR, IDE, r0, DLC 4 = 19 bits), so the
; bytes are kept raw and decoded after the frame.
;
; Stream bit k is bit k%8 of byte k/8. With D data bytes, CRC bits 0-14
; are stream bits 19+8D .. 33+8D, so byte 4+D (1-based) ends on CRC bit
; 12. When it arrives, two things are known without computing a CRC:
; - the engine's CRC register has run over the frame and CRC bits 0-12;
;   its low 13 bits are 0 exactly when those bits were right, and its
;   bits 14 and 13 are then CRC bits 13 and 14 still to come;
; - the stuffing run, tracked per byte with a nibble table (RUNT), and
;   with CRC bits 13 and 14 known, the stuff bits before the CRC
;   delimiter (STUFT): 0 or 1. So the ACK slot is 4 or 5 bit times after
;   the sample of CRC bit 12, which the arrival of byte 4+D times.
; Just before the delimiter's sample the CRC register must read 0 (all
; 15 bits right), at the delimiter the line must be recessive with no
; stuff error; then the chip drives ACK for one bit time and checks the
; ACK delimiter and EOF (8 recessive bits) by sampling the line.
;
; After the frame (the engine ends it at the stuff error EOF makes) the
; host asks (OUT handshake) for a status byte: 0 = good frame, 1 = stuff
; error, 2 = CRC error, 3 = form error (CRC delimiter, ACK delimiter or
; EOF dominant). For 0 it then asks for ID[10:8], ID[7:0], DLC and the
; data bytes. Frames arriving while the host reads are missed.

.equ TX, 0
.equ RX, 1

; data region layout (LOADX reaches 0-255)
.equ RUNT, 0       ; 160 bytes: run state after a nibble, state = 16 * s
.equ STUFT, 160    ; 40 bytes: stuff bits before the delimiter, [s*4 + c13*2 + c14]
.equ FIFO, 200     ; slots 0-10 (10 = newest): bytes 1 .. 3+D
.equ ST, 211       ; run state, 16 * (level * 5 + run - 1)
.equ CNT, 212      ; bytes received
.equ TGT, 213      ; 4 + D: the byte ending on CRC bit 12
.equ DLC, 214      ; DLC field as received
.equ CHI, 215      ; CRC register bits 14:8 at byte 4+D
.equ CLO, 216
.equ STAT, 217
.equ RP, 218       ; decode: next FIFO slot
.equ RB, 219       ; decode: byte being read
.equ RN, 220       ; decode: bits left in RB
.equ ND, 221       ; decode: data bytes left

.equ S0, 80        ; state before SOF: level recessive, run 1 (5 * 16)

; ---- timing: A = the cycle SRX commits byte 4+D; the engine sampled
; CRC bit 12 at A - LAT. The delimiter is sampled at A - LAT + N * 100,
; N = 3 + stuff bits; the ACK slot starts 100 - 62 later.
.equ LAT, 3
.equ TCHK, 73
.equ TACK, 50
.equ TREL, 85

        LDI  R0, 100              ; bit period 100 clocks (500 kbit/s)
        SCFG R0, 0
        LDI  R0, 62               ; sample 62 clocks after an edge
        SCFG R0, 2
        LDI  R0, 0xE5             ; CRC width 15, stuff after 5 equal levels
        SCFG R0, 5
        LDI  R0, 0x99             ; CRC-15 polynomial 0x4599
        SCFG R0, 6
        LDI  R0, 0x45
        SCFG R0, 7
        LDI  R0, 0x98             ; rx_en, receive pin 1, idle recessive (1)
        SCFG R0, 4
        SET  TX, pp, 1

start:  LDI  R0, S0
        STORE R0, ST
        LDI  R0, 0
        STORE R0, CNT
        LDI  R0, 255
        STORE R0, TGT

; ------------------------------------------------------------------ bytes
rxb:    SRX  R0
        BEQ  early                ; end of packet before CRC bit 12
        LOAD R1, CNT
        LDI  R2, 1
        ADD  R1, R2
        STORE R1, CNT
        LOAD R2, TGT
        CMP  R1, R2
        BEQ  tail
        CALL push
        LOAD R1, ST
        CALL runb
        STORE R1, ST
        LOAD R1, CNT
        LDI  R2, 3
        CMP  R1, R2
        BNE  rxb
        CALL getdlc               ; byte 3 holds the end of the DLC
        JMP  rxb

early:  SRD  R1, 0                ; ended before CRC bit 12: a stuff
        TEST R1, 3                ; error (sticky status bit 3), even
        BNE  start                ; inside byte 1; else a glitch
        LDI  R0, 1
        STORE R0, STAT            ; (that end is consumed: no drain)
        JMP  report

; ------------------------------------------------------------------ tail
; Fixed timing from here to the ACK (no data-dependent branch except N).
tail:   SRD  R1, 1
        SRD  R2, 2
        STORE R1, CLO
        STORE R2, CHI
        LOAD R1, ST               ; run state through CRC bit 12
        CALL runb
        SHIFT R1, R               ; s * 4
        SHIFT R1, R
        LOAD R2, CHI
        SHIFT R2, R               ; c13 * 2 + c14 (CHI bits 6, 5)
        SHIFT R2, R
        SHIFT R2, R
        SHIFT R2, R
        SHIFT R2, R
        ADD  R1, R2
        LDI  R2, STUFT
        ADD  R1, R2
        LOADX R1, R1              ; stuff bits before the delimiter
        LDI  R3, 0
        LOAD R2, CLO              ; CRC bits 0-12 right: low 13 bits 0
        CMP  R2, R3
        BNE  crcbad
        LOAD R2, CHI
        ADD  R2, R2
        ADD  R2, R2
        ADD  R2, R2
        CMP  R2, R3
        BNE  crcbad
        TEST R1, 0
        BEQ  n4
        DELAY TCHK
        JMP  chk
n4:     DELAY TCHK + 103
chk:    SRD  R1, 1                ; CRC bits 13, 14 right: register 0
        SRD  R2, 2
        CMP  R1, R3
        BNE  crcbad
        CMP  R2, R3
        BNE  crcbad
        DELAY TACK
        SRD  R0, 0                ; delimiter: recessive, no stuff error
        TEST R0, 7
        BNE  formbad
        TEST R0, 3
        BEQ  stuffbad
        SET  TX, 0                ; ACK
        DELAY TREL
        SET  TX, 1
        LDI  R2, 8                ; ACK delimiter + EOF: 8 recessive bits
eof:    DELAY 85
        SRD  R0, 0
        TEST R0, 7
        BNE  formbad
        LOOP eof, R2
        LDI  R0, 0
        STORE R0, STAT
        JMP  drain

crcbad: LDI  R0, 2
        JMP  bad
stuffbad:
        LDI  R0, 1
        JMP  bad
formbad:
        LDI  R0, 3
bad:    STORE R0, STAT
drain:  SRX  R0                   ; the rest of the packet, to its end
        BNE  drain

; ------------------------------------------------------------------ report
report: LOAD R0, STAT
        CALL putb
        LDI  R1, 0
        CMP  R0, R1
        BNE  start                ; bad frame: status only
        LOAD R1, DLC              ; D = min(DLC, 8); first byte at FIFO + 8 - D
        LDI  R3, 247
        ADD  R3, R1
        BNE  rdok
        LDI  R1, 8
rdok:   STORE R1, ND
        LDI  R2, 255
        XOR  R1, R2               ; -D - 1
        LDI  R2, FIFO + 9
        ADD  R1, R2
        STORE R1, RP
        LDI  R1, 0
        STORE R1, RN
        LDI  R2, 1                ; SOF
        CALL gb
        LDI  R2, 3                ; ID[10:8]
        CALL gb
        CALL putb
        LDI  R2, 8                ; ID[7:0]
        CALL gb
        CALL putb
        LDI  R2, 3                ; RTR, IDE, r0
        CALL gb
        LDI  R2, 4                ; DLC
        CALL gb
        CALL putb
        LOAD R1, ND
        LDI  R2, 0
        CMP  R1, R2
        BEQ  start
rdata:  LDI  R2, 8
        CALL gb
        CALL putb
        LOAD R1, ND
        LDI  R2, 255
        ADD  R1, R2
        STORE R1, ND
        LDI  R2, 0
        CMP  R1, R2
        BNE  rdata
        JMP  start

; ------------------------------------------------------------------ subroutines
; runb: R1 = run state after the 8 bits of R0, LSB first (fixed length;
; R2 = high nibble, R3 = low nibble on return)
runb:   LDI  R2, 0
        ADD  R2, R0
        SHIFT R2, R
        SHIFT R2, R
        SHIFT R2, R
        SHIFT R2, R
        LDI  R3, 0
        ADD  R3, R2
        SHIFT R3, L
        SHIFT R3, L
        SHIFT R3, L
        SHIFT R3, L
        XOR  R3, R0
        ADD  R1, R3
        LOADX R1, R1
        ADD  R1, R2
        LOADX R1, R1
        RET

; push: R0 into the FIFO (R3 clobbered)
push:   LOAD R3, FIFO+1
        STORE R3, FIFO+0
        LOAD R3, FIFO+2
        STORE R3, FIFO+1
        LOAD R3, FIFO+3
        STORE R3, FIFO+2
        LOAD R3, FIFO+4
        STORE R3, FIFO+3
        LOAD R3, FIFO+5
        STORE R3, FIFO+4
        LOAD R3, FIFO+6
        STORE R3, FIFO+5
        LOAD R3, FIFO+7
        STORE R3, FIFO+6
        LOAD R3, FIFO+8
        STORE R3, FIFO+7
        LOAD R3, FIFO+9
        STORE R3, FIFO+8
        LOAD R3, FIFO+10
        STORE R3, FIFO+9
        STORE R0, FIFO+10
        RET

; dlc: from byte 2 bit 7 (DLC3) and byte 3 (R0) bits 0-2 (DLC2-0):
; DLC, and TGT = 4 + min(DLC, 8)
getdlc: LDI  R1, 0
        LOAD R2, FIFO+9
        TEST R2, 7
        BNE  dl2
        LDI  R3, 8
        ADD  R1, R3
dl2:    TEST R0, 0
        BNE  dl1
        LDI  R3, 4
        ADD  R1, R3
dl1:    TEST R0, 1
        BNE  dl0
        LDI  R3, 2
        ADD  R1, R3
dl0:    TEST R0, 2
        BNE  dlx
        LDI  R3, 1
        ADD  R1, R3
dlx:    STORE R1, DLC
        LDI  R3, 247              ; DLC > 8 counts as 8
        ADD  R3, R1
        BNE  dl8
        LDI  R1, 8
dl8:    LDI  R3, 4
        ADD  R1, R3
        STORE R1, TGT
        RET

; gb: R0 = the next R2 stream bits, first one most significant
gb:     LDI  R0, 0
gbl:    LOAD R1, RN
        LDI  R3, 0
        CMP  R1, R3
        BNE  gbh
        LOAD R3, RP               ; next byte
        LOADX R1, R3
        STORE R1, RB
        LDI  R1, 1
        ADD  R3, R1
        STORE R3, RP
        LDI  R1, 8
gbh:    LDI  R3, 255
        ADD  R1, R3
        STORE R1, RN
        LOAD R1, RB
        ADD  R0, R0
        TEST R1, 0
        BNE  gb0
        LDI  R3, 1
        ADD  R0, R3
gb0:    SHIFT R1, R
        STORE R1, RB
        LOOP gbl, R2
        RET

; OUT handshake (host-initiated): R0 -> host
putb:   WAIT HOST_GO, 1
        OUT  R0
        SET  HOST_STATUS, 1
        WAIT HOST_GO, 0
        SET  HOST_STATUS, 0
        RET

.data
        ; RUNT (0-159): run state after a nibble
        .byte 64, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 128
        .byte 0, 32, 16, 16, 0, 0, 0, 0, 96, 80, 80, 80, 96, 96, 112, 128
        .byte 16, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 112, 96, 112, 128
        .byte 32, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 128, 128
        .byte 48, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 144
        .byte 48, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 144
        .byte 48, 32, 16, 16, 0, 0, 0, 16, 80, 80, 80, 80, 96, 96, 112, 80
        .byte 48, 32, 16, 32, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 96
        .byte 48, 48, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 112
        .byte 64, 32, 16, 16, 0, 0, 0, 0, 80, 80, 80, 80, 96, 96, 112, 128
        ; STUFT (160-199): stuff bits among CRC 13, 14 and after them
        .byte 0, 0, 0, 0
        .byte 0, 0, 0, 0
        .byte 1, 0, 0, 0
        .byte 1, 1, 0, 0
        .byte 1, 1, 1, 1
        .byte 0, 0, 0, 0
        .byte 0, 0, 0, 0
        .byte 0, 0, 0, 1
        .byte 0, 0, 1, 1
        .byte 1, 1, 1, 1
