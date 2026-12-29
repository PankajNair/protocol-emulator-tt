; SD card reader in SPI mode (SD Physical Layer Simplified Specification,
; chapter 7), written after the ISA was fixed.
;
; Start-up: 80 clocks with CS high, CMD0 (to idle), CMD8 (voltage check,
; v2 cards), CMD55+ACMD41 until the card leaves idle, CMD58 (OCR: CCS
; says whether blocks are addressed by number (SDHC/SDXC) or by byte
; (SDSC)). Then, per host request, CMD17 reads one 512-byte block, which
; is streamed to the host, and its CRC16 is checked. Every command
; carries a correct CRC7, computed here, though SPI mode checks it only
; for CMD0 and CMD8.
;
; Host protocol (docs/architecture.md handshake):
;   after start-up:  OUT status (0 = ready, else an error code), OUT OCR[31:24]
;   then repeatedly: IN 4 bytes block number (big-endian), then
;                    OUT 512 data bytes (only if the read started), OUT status
; Status: 0 ok, 1 CMD0 not idle, 2 CMD8 echo wrong (not a v2 card),
;         3 ACMD41 never ready, 4 CMD17 rejected, 5 no data token,
;         6 data CRC16 wrong, 7 CMD58 failed.
;
; SPI mode 0, MSB first, SCLK about 390 kHz (start-up must be at most
; 400 kHz; this firmware keeps that speed throughout).
; Pins: MOSI = 0, MISO = 1, SCLK = 2, CS = 3 (as spi.asm).

.equ MOSI, 0
.equ MISO, 1
.equ SCLK, 2
.equ CS, 3
.equ T_HALF, 52                ; 12 + 52 = 64 cycles a half: 390 kHz

; data region
.equ CMD, 0                    ; command frame: index | 0x40, 4 arg bytes, CRC
.equ IDX, 6
.equ HC, 7                     ; 1: block addressing (CCS)
.equ CNT, 8                    ; 2-byte down counter
.equ RESP, 10                  ; last R1
.equ BLK, 12                   ; block number, 4 bytes

        SET  CS, pp, 1
        SET  SCLK, pp, 0
        SET  MOSI, pp, 1
        SET  MISO, in, 0

; ------------------------------------------------------------------ start-up
        LDI  R2, 10               ; 80 clocks, CS high, MOSI high
pw:     LDI  R0, 0xFF
        CALL xfer
        LOOP pw, R2
        SET  CS, 0

        LDI  R0, 0x40             ; CMD0, arg 0
        LDI  R1, 0
        CALL cmd0arg
        CALL command
        CMPI R0, 0x01
        LDI  R3, 1
        BNE  fail

        LDI  R0, 0x48             ; CMD8, arg 0x000001AA
        LDI  R1, 0
        CALL cmd0arg
        LDI  R0, 0x01
        STORE R0, CMD + 3
        LDI  R0, 0xAA
        STORE R0, CMD + 4
        CALL command
        LDI  R3, 2
        CMPI R0, 0x01
        BNE  fail
        CALL rx4                  ; R7 trailer: ..., voltage 0x1, pattern 0xAA
        LOAD R0, BLK + 2
        ANDI R0, 0x0F
        CMPI R0, 0x01
        BNE  fail
        LOAD R0, BLK + 3
        CMPI R0, 0xAA
        BNE  fail

        LDI  R0, 0
        STORE R0, CNT
acmd:   LDI  R0, 0x77             ; CMD55
        LDI  R1, 0
        CALL cmd0arg
        CALL command
        LDI  R0, 0x69             ; ACMD41, HCS
        LDI  R1, 0
        CALL cmd0arg
        LDI  R0, 0x40
        STORE R0, CMD + 1
        CALL command
        CMPI R0, 0x00
        BEQ  ready
        LOAD R0, CNT
        ADDI R0, 1
        STORE R0, CNT
        LDI  R3, 3
        BEQ  fail                 ; carry: 256 tries
        JMP  acmd

ready:  LDI  R0, 0x7A             ; CMD58: read OCR
        LDI  R1, 0
        CALL cmd0arg
        CALL command
        LDI  R3, 7
        CMPI R0, 0x00
        BNE  fail
        CALL rx4
        LOAD R0, BLK
        STORE R0, CMD + 5         ; keep OCR[31:24] for the host
        LDI  R1, 0
        TEST R0, 6                ; CCS
        BNE  sdsc
        LDI  R1, 1
sdsc:   STORE R1, HC
        LDI  R0, 0
        CALL putb                 ; status: ready
        LOAD R0, CMD + 5
        CALL putb

; ------------------------------------------------------------------ reads
req:    LDI  R2, BLK
rq:     CALL getb
        STOREX R0, R2
        ADDI R2, 1
        CMPI R2, BLK + 4
        BNE  rq
        LDI  R0, 0x51             ; CMD17
        STORE R0, CMD
        LOAD R0, HC
        CMPI R0, 1
        BEQ  byblk
        ; SDSC: byte address = block * 512
        LOAD R0, BLK + 1
        SHIFT R0, L
        LOAD R1, BLK + 2
        TEST R1, 7
        BNE  a0
        ORI  R0, 1
a0:     STORE R0, CMD + 1
        SHIFT R1, L
        LOAD R0, BLK + 3
        TEST R0, 7
        BNE  a1
        ORI  R1, 1
a1:     STORE R1, CMD + 2
        SHIFT R0, L
        STORE R0, CMD + 3
        LDI  R0, 0
        STORE R0, CMD + 4
        JMP  go
byblk:  LDI  R2, 0
bb:     MOV  R1, R2
        ADDI R1, BLK
        LOADX R0, R1
        MOV  R1, R2
        ADDI R1, CMD + 1
        STOREX R0, R1
        ADDI R2, 1
        CMPI R2, 4
        BNE  bb
go:     CALL command
        LDI  R3, 4
        CMPI R0, 0x00
        BNE  fail
        LDI  R0, 0                ; wait for the data token, up to 65536 bytes
        STORE R0, CNT
        STORE R0, CNT + 1
tok:    LDI  R0, 0xFF
        CALL xfer
        CMPI R0, 0xFE
        BEQ  data
        LOAD R0, CNT
        ADDI R0, 1
        STORE R0, CNT
        BNE  tok
        LOAD R0, CNT + 1
        ADDI R0, 1
        STORE R0, CNT + 1
        LDI  R3, 5
        BEQ  fail
        JMP  tok

data:   LDI  R2, 0                ; CRC16 high
        LDI  R3, 0                ; CRC16 low
        STORE R2, CMD + 4         ; kept in memory across xfer/putb
        STORE R3, CMD + 5
        LDI  R0, 0
        STORE R0, CNT
        LDI  R0, 2
        STORE R0, CNT + 1         ; 2 x 256 bytes
db:     LDI  R0, 0xFF
        CALL xfer
        STORE R0, IDX
        CALL putb
        LOAD R0, IDX
        CALL crc16
        LOAD R0, CNT
        ADDI R0, 1
        STORE R0, CNT
        BNE  db
        LOAD R0, CNT + 1
        LDI  R1, 1
        SUB  R0, R1
        STORE R0, CNT + 1
        CMPI R0, 0
        BNE  db
        LDI  R0, 0xFF             ; the card's CRC16, high byte first
        CALL xfer
        CALL crc16
        LDI  R0, 0xFF
        CALL xfer
        CALL crc16
        LOAD R2, CMD + 4          ; over data and CRC: 0 if it matches
        LOAD R3, CMD + 5
        OR   R2, R3
        LDI  R0, 0
        CMPI R2, 0
        BEQ  rdone
        LDI  R0, 6
rdone:  CALL putb
        LDI  R0, 0xFF             ; release: one more byte of clocks
        CALL xfer
        JMP  req

fail:   MOV  R0, R3
        CALL putb
        SET  CS, 1
        HALT

; ------------------------------------------------------------------ subroutines
; in the data region's free words (the data uses bytes 0-15 of it)
        .org 272
; cmd0arg: CMD = R0, arguments = 0
cmd0arg: STORE R0, CMD
        STORE R1, CMD + 1
        STORE R1, CMD + 2
        STORE R1, CMD + 3
        STORE R1, CMD + 4
        RET

; command: append CRC7 to CMD[0..4], send the 6 bytes, then poll up to 9
; bytes for R1 (top bit 0). R0 = R1 (0xFF if none).
command: LDI  R2, 0               ; CRC7
        LDI  R3, CMD
cc:     LOADX R0, R3
        STORE R3, IDX
        LDI  R1, 8
c7:     MOV  R3, R2               ; feedback = crc bit 6 ^ data bit 7
        SHIFT R3, L
        XOR  R3, R0
        SHIFT R2, L
        ANDI R2, 0x7F
        TEST R3, 7
        BNE  c7n
        XORI R2, 0x09
c7n:    SHIFT R0, L
        LOOP c7, R1
        LOAD R3, IDX
        ADDI R3, 1
        CMPI R3, CMD + 5
        BNE  cc
        SHIFT R2, L
        ORI  R2, 1                ; CRC7 << 1 | end bit
        STORE R2, CMD + 5
        LDI  R3, CMD
csend:  LOADX R0, R3
        STORE R3, IDX
        CALL xfer
        LOAD R3, IDX
        ADDI R3, 1
        CMPI R3, CMD + 6
        BNE  csend
        LDI  R2, 9
cr:     LDI  R0, 0xFF
        CALL xfer
        TEST R0, 7
        BNE  crd
        LOOP cr, R2
crd:    STORE R0, RESP
        RET

; rx4: four more response bytes into BLK..BLK+3
rx4:    LDI  R2, BLK
r4:     LDI  R0, 0xFF
        CALL xfer
        STOREX R0, R2
        ADDI R2, 1
        CMPI R2, BLK + 4
        BNE  r4
        RET

; crc16: CRC-16/XMODEM (poly 0x1021, MSB first) of byte R0 into the CRC
; kept at CMD+4 (high), CMD+5 (low). Uses R0-R3.
crc16:  LOAD R2, CMD + 4
        LOAD R3, CMD + 5
        XOR  R2, R0
        LDI  R1, 8
cb:     TEST R2, 7
        BEQ  cbx
        CALL shl
        JMP  cbn
cbx:    CALL shl
        XORI R2, 0x10
        XORI R3, 0x21
cbn:    LOOP cb, R1
        STORE R2, CMD + 4
        STORE R3, CMD + 5
        RET
shl:    SHIFT R2, L               ; R2:R3 <<= 1
        TEST R3, 7
        SHIFT R3, L
        BNE  shl0
        ORI  R2, 1
shl0:   RET

; xfer: send R0, receive into R0 (SPI mode 0). Uses R1 as its bit counter;
; no caller keeps anything in R1 across it.
xfer:   LDI  R1, 8
xb:     OUTB R0, MOSI, 7
        DELAY T_HALF
        SET  SCLK, 1
        SHIFT R0, L
        INB  R0, MISO, 0
        DELAY T_HALF
        SET  SCLK, 0
        LOOP xb, R1
        RET

getb:   WAIT HOST_GO, 1
        IN   R0
        SET  HOST_STATUS, 1
        WAIT HOST_GO, 0
        SET  HOST_STATUS, 0
        RET
putb:   WAIT HOST_GO, 1
        OUT  R0
        SET  HOST_STATUS, 1
        WAIT HOST_GO, 0
        SET  HOST_STATUS, 0
        RET

.data
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
