; Modbus RTU server (slave), address 0x11, 19200 baud 8N2, on an RS-485
; transceiver. Written from "Modbus over Serial Line" v1.02 and the Modbus
; application protocol v1.1b3, after the ISA was fixed.
;
; Eight 16-bit holding registers (0-7).
;   03 Read Holding Registers: start, quantity 1-8 -> byte count, values
;   06 Write Single Register:  address, value      -> echo of the request
;   anything else              -> exception 01 (illegal function)
;   register out of range      -> exception 02 (illegal data address)
;   quantity 0 or > 125        -> exception 03 (illegal data value)
; Address 0 is a broadcast: a write is done, nothing is sent back. Frames
; for other addresses, with a bad CRC, or longer than 16 bytes are
; dropped silently, as the spec requires.
;
; Framing is by silence, as RTU defines it. A frame starts after at least
; 3.5 character times of idle line. A gap of more than 1.5 characters
; inside a frame makes it incomplete (dropped). 3.5 characters of silence
; end it. One character is 11 bits (8N2) = 28644 cycles at 50 MHz.
;
; CRC-16/MODBUS (reflected polynomial 0xA001, initial 0xFFFF), bit by
; bit. Run over a whole frame including its CRC it gives 0, which is how
; a received frame is checked.
;
; Pins: DE = 0 (RS-485 driver enable, high while sending), TX = 2,
; RX = 3.

.equ DE, 0
.equ TX, 2
.equ RX, 3
.equ MYADDR, 0x11
.equ BIT, 2604                 ; 19200 baud
.equ MAXLEN, 16

; data region
.equ BUF, 0                    ; received frame, 16 bytes
.equ OUTB_, 16                 ; response being built, 24 bytes
.equ REGS, 48                  ; 8 registers, big-endian: hi, lo
.equ IDX, 64                   ; crc: next byte
.equ END, 65                   ; crc / tx: one past the last byte
.equ LEN, 66                   ; received frame length

        SET  DE, pp, 0
        SET  TX, pp, 1
        SET  RX, in, 0

; ------------------------------------------------------------------ framing
; sync: wait for 3.5 characters of silence (4 x 25600 >= 100254 cycles)
sync:   WAIT RX, 1
        LDI  R1, 4
syl:    WAIT RX, 0, 25600
        BNE  sync                 ; flag 0: the line moved -- start again
        LOOP syl, R1
        WAIT RX, 0                ; first start bit of a frame
        LDI  R3, BUF
fb:     CALL rxbyte
        BNE  sync                 ; bad stop bit
        STOREX R0, R3
        ADDI R3, 1
        CMPI R3, BUF + MAXLEN
        BEQ  sync                 ; too long
        ; we are mid first stop bit (9.5 bits in); 1.5 characters of
        ; silence after the second stop bit = 18 bits from here
        WAIT RX, 0, 31744
        BNE  fb                   ; flag 0: next character
        WAIT RX, 0, 15360
        BNE  fb
        ; 1.5 characters gone: a character before 3.5 means incomplete
        WAIT RX, 0, 31744
        BNE  sync
        WAIT RX, 0, 25600
        BNE  sync
        STORE R3, LEN             ; frame complete

; ------------------------------------------------------------------ check
        CMPLTI R3, BUF + 4
        BEQ  sync                 ; shorter than address, function, CRC
        LDI  R0, BUF
        STORE R0, IDX
        STORE R3, END
        CALL crc
        CMPI R2, 0
        BNE  sync
        CMPI R3, 0
        BNE  sync
        LOAD R0, BUF              ; address
        CMPI R0, MYADDR
        BEQ  mine
        CMPI R0, 0
        BNE  sync                 ; someone else's
mine:   LOAD R0, BUF + 1          ; function
        CMPI R0, 3
        BEQ  f03
        CMPI R0, 6
        BEQ  f06
        LDI  R1, 1                ; illegal function
        JMP  exc

; ------------------------------------------------------------------ 06
f06:    LOAD R0, LEN
        CMPI R0, 8
        BNE  sync
        LOAD R0, BUF + 2          ; address must be 0-7
        CMPI R0, 0
        BNE  e02
        LOAD R0, BUF + 3
        CMPLTI R0, 8
        BNE  e02
        ADD  R0, R0               ; REGS + 2 * address
        ADDI R0, REGS
        LOAD R1, BUF + 4
        STOREX R1, R0
        ADDI R0, 1
        LOAD R1, BUF + 5
        STOREX R1, R0
        LOAD R0, BUF
        CMPI R0, 0
        BEQ  sync                 ; broadcast: no reply
        LDI  R0, BUF              ; reply: the request itself, CRC included
        STORE R0, IDX
        LDI  R0, BUF + 8
        STORE R0, END
        JMP  send

; ------------------------------------------------------------------ 03
f03:    LOAD R0, BUF
        CMPI R0, 0
        BEQ  sync                 ; a read cannot be broadcast
        LOAD R0, LEN
        CMPI R0, 8
        BNE  sync
        LOAD R0, BUF + 4          ; quantity 1-125, else exception 03
        CMPI R0, 0
        BNE  e03
        LOAD R0, BUF + 5
        CMPI R0, 0
        BEQ  e03
        CMPLTI R0, 126
        BNE  e03
        LOAD R1, BUF + 2          ; start + quantity <= 8, else exception 02
        CMPI R1, 0
        BNE  e02
        LOAD R1, BUF + 3
        ADD  R1, R0
        BEQ  e02                  ; carry: far beyond
        CMPLTI R1, 9
        BNE  e02
        LDI  R1, MYADDR           ; reply header
        STORE R1, OUTB_
        LDI  R1, 3
        STORE R1, OUTB_ + 1
        ADD  R0, R0               ; byte count
        STORE R0, OUTB_ + 2
        LOAD R1, BUF + 3          ; R1 = REGS + 2 * start
        ADD  R1, R1
        ADDI R1, REGS
        LDI  R2, OUTB_ + 3
cp:     LOADX R3, R1
        STOREX R3, R2
        ADDI R1, 1
        ADDI R2, 1
        LOOP cp, R0
        JMP  reply                ; R2 = one past the data

e02:    LDI  R1, 2
        JMP  exc
e03:    LDI  R1, 3
exc:    LOAD R0, BUF
        CMPI R0, 0
        BEQ  sync                 ; never answer a broadcast
        STORE R0, OUTB_
        LOAD R0, BUF + 1
        ORI  R0, 0x80
        STORE R0, OUTB_ + 1
        STORE R1, OUTB_ + 2
        LDI  R2, OUTB_ + 3

; reply: CRC over OUTB_..R2-1, appended low byte first, then send
reply:  STORE R2, END
        LDI  R0, OUTB_
        STORE R0, IDX
        CALL crc
        LOAD R0, END
        STOREX R2, R0
        ADDI R0, 1
        STOREX R3, R0
        ADDI R0, 1
        STORE R0, END
        LDI  R0, OUTB_
        STORE R0, IDX

; send: bytes IDX..END-1, driver enabled for the whole frame
send:   SET  DE, 1
sl:     LOAD R1, IDX
        LOADX R0, R1
        ADDI R1, 1
        STORE R1, IDX
        CALL txbyte
        LOAD R1, IDX
        LOAD R0, END
        CMP  R1, R0
        BNE  sl
        SET  DE, 0
        JMP  sync

; ------------------------------------------------------------------ subroutines
; crc: CRC-16/MODBUS of bytes IDX..END-1 into R3:R2 (high:low). IDX moves.
crc:    LDI  R2, 0xFF
        LDI  R3, 0xFF
cbyte:  LOAD R1, IDX
        LOADX R0, R1
        ADDI R1, 1
        STORE R1, IDX
        XOR  R2, R0
        LDI  R1, 8
cbit:   MOV  R0, R2
        ANDI R0, 1                ; the bit about to drop out
        SHIFT R2, R
        TEST R3, 0
        SHIFT R3, R
        BNE  cb1
        ORI  R2, 0x80             ; high byte's bit 0 into low byte's bit 7
cb1:    CMPI R0, 1
        BNE  cb2
        XORI R2, 0x01
        XORI R3, 0xA0
cb2:    LOOP cbit, R1
        LOAD R1, IDX
        LOAD R0, END
        CMP  R1, R0
        BNE  cbyte
        RET

; rxbyte: the start bit has just been seen; R0 = the byte, LSB first.
; Flag 1: stop bit good. Uses R1.
rxbyte: DELAY 3872                ; middle of bit 0 (1.5 bits, less overhead)
        LDI  R1, 8
rxl:    SHIFT R0, R
        INB  R0, RX, 7
        DELAY 2592                ; BIT less the loop's 4 instructions
        LOOP rxl, R1
        LDI  R1, 0                ; mid first stop bit
        INB  R1, RX, 0
        TEST R1, 0
        RET

; txbyte: send R0, 8N2. Uses R0, R1.
txbyte: SET  TX, 0
        DELAY 2592
        LDI  R1, 8
txl:    OUTB R0, TX, 0
        DELAY 2592
        SHIFT R0, R
        LOOP txl, R1
        SET  TX, 1                ; two stop bits
        DELAY 2592
        DELAY 2592
        RET

.data
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0x12, 0x34, 0x00, 0x01, 0xAB, 0xCD, 0x00, 0x00   ; REGS 0-3
        .byte 0xFF, 0xFF, 0x80, 0x00, 0x00, 0x2A, 0x55, 0xAA   ; REGS 4-7
        .byte 0, 0, 0                                          ; IDX, END, LEN
