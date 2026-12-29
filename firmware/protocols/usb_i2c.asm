; USB-to-I2C bridge: the chip enumerates as a USB 1.1 low-speed HID
; device (vendor-defined reports, so no driver beyond the OS's HID one),
; and a PC program runs I2C transactions through it -- in the spirit of
; the MCP2221 or CP2112 bridge chips.
;
; A command is an 8-byte HID output report, sent with SET_REPORT on the
; control endpoint:
;     [1, addr7, nwrite (0-4), nread (0-6), w0, w1, w2, w3]
; The chip finishes the control transfer, then runs the transaction on
; I2C: START, address+W and the nwrite bytes (if any, or if nread = 0),
; then (if nread > 0) a repeated START, address+R and nread bytes, ACKing
; all but the last; STOP. The result is the next 8-byte input report on
; interrupt endpoint 0x81 (NAK until it is ready):
;     [status, n, r0..r5]   status 0 ok, 1 address NACKed,
;                           2 data byte NACKed, 3 bad command
;
; One thread does both. USB low-speed must answer a token within 7.5 bit
; times (83 instructions); with a second thread busy every instruction
; takes twice as long, so the I2C transaction runs in the gap after the
; control transfer instead -- at most about 1.2 ms at 100 kHz, inside the
; 10 ms interrupt polling interval this device declares.
;
; The USB side is usb_kbd.asm's (the serial engine does the bit level;
; firmware does tokens, CRC5, control transfers, toggles, bus reset).
; Pins: D+ = 0, D- = 1 (1.5 kOhm pull-up on D-); I2C SDA = 2, SCL = 3,
; open-drain with external pull-ups, 100 kHz, clock stretching honoured.
;
; VID/PID 1209:0002, a pid.codes test ID.

; ------------------------------------------------------------ data map
.equ DEV, 0                     ; device descriptor, 18 bytes
.equ CFG, 18                    ; configuration descriptor set, 34 bytes
.equ REP, 52                    ; HID report descriptor, 27 bytes
.equ REPLEN, 27
.equ CMD, 80                    ; last command report
.equ RES, 88                    ; result report
; variables (LOAD/STORE only), offsets 96-119
.equ ADDR, 96                  ; device address
.equ NEWA, 97                  ; address to take after the status stage
.equ T0B, 98                   ; expected 2nd token byte for EP0 (CRC5 << 3)
.equ T1A, 99                   ; expected 1st token byte for EP1 (addr | 0x80)
.equ T1B, 100
.equ STAGE, 101                 ; EP0 IN: 0 nothing (NAK), 1 data, 2 status ZLP, 3 STALL
.equ PTR, 102                   ; EP0 data: next descriptor byte
.equ LEFT, 103                  ; EP0 data: bytes left
.equ NCH, 104                   ; bytes in the chunk last sent
.equ TOG0, 105                  ; next DATA PID on EP0
.equ TOG1, 106                  ; next DATA PID on EP1
.equ CONFD, 107                 ; configured
.equ PEND, 108                  ; 1: a SET_REPORT's data stage is expected
.equ CMDRDY, 109                ; 1: a command waits to run
.equ RESRDY, 110                ; 1: a result waits on EP1
.equ S_RT, 111                  ; SETUP: bmRequestType
.equ S_REQ, 112             ; bRequest, wValue L/H, wLength L/H
.equ S_VL, 113
.equ S_VH, 114
.equ S_LL, 115
.equ S_LH, 116
.equ I2CN, 117                  ; I2C: bytes left
.equ I2CP, 118                  ; I2C: next data offset
.equ ST, 119                    ; I2C: status

.equ PIDSETUP, 0x2D
.equ PIDIN, 0x69
.equ PIDOUT, 0xE1
.equ DATA0, 0xC3
.equ DATA1, 0x4B
.equ ACK, 0xD2
.equ NAK, 0x5A
.equ STALL, 0x1E
.equ MODE_DATA, 0xE7            ; nrzi diff se0 crc_tx crc_inv rx_en
.equ MODE_HS, 0x87              ; the same without the CRC
.equ BT, 608                    ; byte timeout inside a packet (clocks; ~2.3 bytes)
.equ SDA, 2
.equ SCL, 3
.equ TQ, 230                    ; I2C: a quarter-ish of the 10 us bit, less overhead

; ------------------------------------------------------------ engine set-up
        LDI  R0, 33             ; bit period (1.5 Mbit/s at 50 MHz, 1% fast)
        SCFG R0, 0
        LDI  R0, 16             ; sample mid-bit
        SCFG R0, 2
        LDI  R0, 0xF7           ; stuff after 7 equal levels, CRC width 16
        SCFG R0, 5
        LDI  R0, 0x05           ; CRC16 polynomial 0x8005
        SCFG R0, 6
        LDI  R0, 0x80
        SCFG R0, 7
        LDI  R0, 0x12           ; CRC from byte 2 (after SYNC, PID), all ones
        SCFG R0, 8
        LDI  R0, MODE_DATA
        SCFG R0, 4

        SET  SDA, od, 1
        SET  SCL, od, 1

; ------------------------------------------------------------ bus reset
reset:  LDI  R0, 0
        STORE R0, ADDR
        STORE R0, NEWA
        STORE R0, STAGE
        STORE R0, CONFD
        STORE R0, PEND
        STORE R0, CMDRDY
        STORE R0, RESRDY
        LDI  R0, DATA0
        STORE R0, TOG1
newadr: LOAD R0, NEWA           ; take the address, precompute its tokens
        STORE R0, ADDR
        CALL crc5               ; EP0: addr, CRC5(addr, 0)
        STORE R1, T0B
        LOAD R0, ADDR
        LDI  R1, 0x80
        XOR  R0, R1
        STORE R0, T1A
        CALL crc5               ; EP1: addr | 0x80, CRC5(addr, 1)
        STORE R1, T1B

; ------------------------------------------------------------ packets
idle:   SRX  R0, 4000
        BEQ  quiet
        LDI  R1, 0x80           ; SYNC
        CMP  R0, R1
        BNE  drain
        SRX  R0, BT             ; PID
        BEQ  idle
        LDI  R1, PIDSETUP
        CMP  R0, R1
        BEQ  setup
        LDI  R1, PIDIN
        CMP  R0, R1
        BEQ  intok
        LDI  R1, PIDOUT
        CMP  R0, R1
        BEQ  outtok
drain:  SRX  R0, BT             ; not for us: skip to its end
        BNE  drain
        JMP  idle

; ------------------------------------------------------------ SETUP
setup:  CALL tok
        BNE  idle
        SRX  R0, BT             ; DATA0: SYNC, PID
        SRX  R0, BT
        SRX  R0, BT             ; bmRequestType
        STORE R0, S_RT
        SRX  R0, BT
        STORE R0, S_REQ
        SRX  R0, BT
        STORE R0, S_VL
        SRX  R0, BT
        STORE R0, S_VH
        SRX  R0, BT             ; wIndex
        SRX  R0, BT
        SRX  R0, BT
        STORE R0, S_LL
        SRX  R0, BT
        STORE R0, S_LH
        SRX  R0, BT             ; CRC16
        SRX  R0, BT
        CALL crcok              ; flag 1: good packet
        BNE  idle
        CALL sendack
        LDI  R0, DATA1          ; the data/status stage starts with DATA1
        STORE R0, TOG0
        LOAD R0, ADDR
        STORE R0, NEWA
        LDI  R2, 0
        LOAD R0, S_REQ
        CMPI R0, 6
        BEQ  getdsc
        CMPI R0, 5
        BNE  setcfg
        LOAD R0, S_VL           ; SET_ADDRESS: after the status stage
        STORE R0, NEWA
        JMP  stage2
setcfg: CMPI R0, 9              ; SET_CONFIGURATION or HID SET_REPORT
        BNE  stage2
        LOAD R0, S_RT
        CMPI R0, 0x21
        BEQ  setrep
        LDI  R0, 1
        STORE R0, CONFD
        JMP  stage2
setrep: LDI  R0, 1              ; its 8 bytes come in the OUT data stage
        STORE R0, PEND
stage2: LDI  R0, 2              ; status stage: a zero-length IN
        JMP  setstg

getdsc: LOAD R0, S_VH
        LDI  R3, 18
        CMPI R0, 1
        BEQ  gd                 ; device: R2 = DEV = 0
        LDI  R2, CFG
        LDI  R3, 34
        CMPI R0, 2
        BEQ  gd
        LDI  R2, REP
        LDI  R3, REPLEN
        CMPI R0, 0x22
        BEQ  gd
        LDI  R0, 3              ; unknown descriptor: STALL
        JMP  setstg
gd:     STORE R2, PTR
        LOAD R0, S_LH           ; LEFT = min(length, wLength)
        CMPI R0, 0
        BNE  gd1
        LOAD R0, S_LL
        MOV  R1, R0
        SUB  R1, R3             ; borrow iff wLength < length
        BNE  gd1
        MOV  R3, R0
gd1:    STORE R3, LEFT
        LDI  R0, 1
setstg: STORE R0, STAGE
        JMP  idle

; ------------------------------------------------------------ OUT on EP0
outtok: CALL tok
        BNE  idle
        LOAD R0, PEND
        CMPI R0, 1
        BEQ  outrep
odrain: SRX  R0, BT             ; a status-stage ZLP: drain it
        BNE  odrain
        CALL crcchk             ; (odrain took the end already)
        BNE  idle
        CALL sendack
        JMP  idle
outrep: SRX  R0, BT             ; SET_REPORT data: SYNC, PID, 8 bytes, CRC16
        SRX  R0, BT
        LDI  R2, CMD
orl:    SRX  R0, BT
        BEQ  idle               ; cut short
        STOREX R0, R2
        ADDI R2, 1
        CMPI R2, CMD + 8
        BNE  orl
        SRX  R0, BT
        SRX  R0, BT
        CALL crcok
        BNE  idle               ; bad CRC: no ACK, the host sends it again
        CALL sendack
        LDI  R0, 0
        STORE R0, PEND
        LDI  R0, 1
        STORE R0, CMDRDY
        JMP  idle

; ------------------------------------------------------------ IN
intok:  CALL tok
        BEQ  in0
        LOAD R0, T1A            ; EP1?
        CMP  R2, R0
        BNE  idle
        LOAD R0, T1B
        CMP  R3, R0
        BNE  idle
        LOAD R0, CONFD          ; EP1: the result report, once it exists
        CMPI R0, 1
        BNE  sendnak
        LOAD R0, RESRDY
        CMPI R0, 1
        BNE  sendnak
        LOAD R0, TOG1
        LDI  R2, RES
        LDI  R3, 8
        CALL txd
        CALL rxack
        BNE  idle
        LOAD R0, TOG1
        XORI R0, 0x88           ; DATA0 <-> DATA1
        STORE R0, TOG1
        LDI  R0, 0
        STORE R0, RESRDY
        JMP  idle

in0:    LOAD R0, STAGE
        CMPI R0, 1
        BEQ  in0dat
        CMPI R0, 2
        BEQ  in0zlp
        CMPI R0, 3
        BNE  sendnak
        LDI  R0, STALL
        JMP  hsgo
sendnak: LDI R0, NAK
hsgo:   CALL hs
        JMP  idle

in0zlp: LDI  R0, DATA1          ; status stage: zero-length DATA1
        LDI  R3, 0
        CALL txd
        CALL rxack
        BNE  idle
        LDI  R0, 0
        STORE R0, STAGE
        LOAD R0, CMDRDY         ; a SET_REPORT just completed: run it now
        CMPI R0, 1
        BNE  newadr
        CALL i2cdo
        JMP  newadr             ; (SET_ADDRESS takes effect here too)

in0dat: LOAD R1, LEFT           ; chunk = min(8, LEFT)
        LDI  R3, 8
        CMPLTI R1, 8
        BNE  in0c
        MOV  R3, R1
in0c:   STORE R3, NCH
        LOAD R0, TOG0
        LOAD R2, PTR
        CALL txd
        CALL rxack
        BNE  idle               ; no ACK: the host repeats the IN, we resend
        LOAD R1, NCH
        LOAD R0, PTR
        ADD  R0, R1
        STORE R0, PTR
        LOAD R0, LEFT
        SUB  R0, R1
        STORE R0, LEFT
        LOAD R0, TOG0
        XORI R0, 0x88
        STORE R0, TOG0
        JMP  idle

; (I2C byte receive, in the program region's last free words)
; irb: receive a byte into R0; ACK it if R1 != 0, else NACK. Uses R0, R1.
irb:    STORE R1, ST
        SET  SDA, 1
        LDI  R1, 8
irbl:   DELAY TQ
        SET  SCL, 1
        WAIT SCL, 1, 31744
        SHIFT R0, L
        INB  R0, SDA, 0
        DELAY TQ
        SET  SCL, 0
        LOOP irbl, R1
        LOAD R1, ST
        CMPI R1, 0
        BEQ  irn
        SET  SDA, 0             ; ACK: more wanted
irn:    DELAY TQ
        CALL sclhi
        SET  SCL, 0
        SET  SDA, 1
        RET


; ------------------------------------------------------------ subroutines
; In the data region's free words: descriptors, reports and variables
; take data offsets 0-119 (words 256-315); code from word 316.
        .org 316
; tok: read a token's two bytes into R2, R3 and its end; flag 1 iff it
; is for EP0 at our address.
tok:    SRX  R2, BT
        SRX  R3, BT
        SRX  R0, BT
        LOAD R0, ADDR
        CMP  R2, R0
        BNE  tokx
        LOAD R0, T0B
        CMP  R3, R0
tokx:   RET

; crcok: wait for the end of a data packet; flag 1 iff its CRC16 is good
crcok:  SRX  R0, BT
crcchk: SRD  R0, 1              ; residual 0x800D
        LDI  R1, 0x0D
        CMP  R0, R1
        BNE  crcx
        SRD  R0, 2
        LDI  R1, 0x80
        CMP  R0, R1
crcx:   RET

; rxack: receive the host's handshake; flag 1 iff it is an ACK
rxack:  SRD  R0, 0              ; our packet is still going out
        TEST R0, 5
        BEQ  rxack
        SRX  R0, 992            ; SYNC (16 bit times + slack)
        SRX  R0, BT             ; PID
        SRX  R1, BT             ; end
        LDI  R1, ACK
        CMP  R0, R1
        RET

; txd: data packet: SYNC, PID R0, R3 bytes from data offset R2, CRC16
txd:    DELAY 40                ; >= 2 bit times after the host's EOP
        LDI  R1, MODE_DATA
        SCFG R1, 4
        LDI  R1, 0x80
        STX  R1
        STX  R0
        LDI  R0, 0
        CMP  R3, R0
        BEQ  txdx
        LDI  R0, 1
txdl:   LOADX R1, R2
        STX  R1
        ADD  R2, R0
        LOOP txdl, R3
txdx:   RET

; sendack / hs: handshake packet: SYNC, PID R0, no CRC
sendack: LDI R0, ACK
hs:     DELAY 40
        LDI  R1, MODE_HS
        SCFG R1, 4
        LDI  R1, 0x80
        STX  R1
        STX  R0
        RET

; crc5: R1 = CRC5 of a token's 11 bits (R0 = first byte, then three 0s:
; endpoint bits 1-3), shifted into place (<< 3) for the second byte.
crc5:   LDI  R1, 0x1F
        LDI  R2, 11
c5l:    LDI  R3, 0
        XOR  R3, R1
        XOR  R3, R0             ; bit 0: crc ^ data
        SHIFT R1, R
        SHIFT R0, R
        TEST R3, 0
        BNE  c5n
        LDI  R3, 0x14
        XOR  R1, R3
c5n:    LOOP c5l, R2
        LDI  R3, 0x1F
        XOR  R1, R3
        SHIFT R1, L
        SHIFT R1, L
        SHIFT R1, L
        RET


; nothing for 80 us: a bus reset is SE0 for >= 2.5 us (a keep-alive
; EOP is 1.3 us), so SE0 seen twice 5 us apart is a reset
quiet:  SRD  R0, 0
        TEST R0, 6
        BNE  idle
        DELAY 250
        SRD  R0, 0
        TEST R0, 6
        BNE  idle
        JMP  reset

; i2cdo: run CMD on I2C, leave the result in RES, RESRDY = 1
i2cdo:  LDI  R0, 0
        STORE R0, CMDRDY
        STORE R0, RES + 1
        LDI  R3, 3              ; bad command unless op 1, nwrite <= 4, nread <= 6
        LOAD R0, CMD
        CMPI R0, 1
        BNE  idone
        LOAD R0, CMD + 2
        CMPLTI R0, 5
        BNE  idone
        LOAD R0, CMD + 3
        CMPLTI R0, 7
        BNE  idone
        LDI  R3, 0
        LOAD R0, CMD + 2        ; write phase unless it is a pure read
        CMPI R0, 0
        BNE  iw
        LOAD R0, CMD + 3
        CMPI R0, 0
        BNE  ird
iw:     CALL istart
        LOAD R0, CMD + 1
        ADD  R0, R0             ; addr << 1 | W
        CALL iwb
        LDI  R3, 1
        BNE  istop0             ; address NACK
        LOAD R0, CMD + 2
        STORE R0, I2CN
        LDI  R0, CMD + 4
        STORE R0, I2CP
iwl:    LOAD R0, I2CN
        CMPI R0, 0
        BEQ  ird
        ADDI R0, 255            ; I2CN - 1
        STORE R0, I2CN
        LOAD R2, I2CP
        LOADX R0, R2
        ADDI R2, 1
        STORE R2, I2CP
        CALL iwb
        LDI  R3, 2
        BNE  istop0             ; data NACK
        JMP  iwl
ird:    LOAD R0, CMD + 3
        CMPI R0, 0
        BEQ  iok
        CALL istart             ; (repeated) START
        LOAD R0, CMD + 1
        ADD  R0, R0
        ORI  R0, 1              ; addr << 1 | R
        CALL iwb
        LDI  R3, 1
        BNE  istop0
        LOAD R0, CMD + 3
        STORE R0, I2CN
        STORE R0, RES + 1
        LDI  R0, RES + 2
        STORE R0, I2CP
irl:    LOAD R1, I2CN
        ADDI R1, 255
        STORE R1, I2CN          ; R1 = bytes still to come after this one
        CALL irb                ; ACKs unless R1 = 0
        LOAD R2, I2CP
        STOREX R0, R2
        ADDI R2, 1
        STORE R2, I2CP
        LOAD R1, I2CN
        CMPI R1, 0
        BNE  irl
iok:    LDI  R3, 0
istop0: CALL istop
        CMPI R3, 0
        BEQ  idone
        LDI  R0, 0
        STORE R0, RES + 1       ; no data on an error
idone:  STORE R3, RES
        LDI  R0, 1
        STORE R0, RESRDY
        RET

; sclhi: release SCL, wait while the target stretches it, hold it high
sclhi:  SET  SCL, 1
        WAIT SCL, 1, 31744
        DELAY TQ
        RET
; istart: START, or a repeated START with SCL low
istart: SET  SDA, 1
        DELAY TQ
        CALL sclhi
        SET  SDA, 0
        DELAY TQ
        SET  SCL, 0
        RET
; istop: STOP from SCL low
istop:  SET  SDA, 0
        DELAY TQ
        CALL sclhi
        SET  SDA, 1
        DELAY TQ
        RET
; iwb: send R0 MSB first; flag 1 = ACKed. Uses R0, R1.
iwb:    LDI  R1, 8
iwbl:   OUTB R0, SDA, 7
        DELAY TQ
        CALL sclhi
        SET  SCL, 0
        SHIFT R0, L
        LOOP iwbl, R1
        SET  SDA, 1             ; the target's ACK
        DELAY TQ
        SET  SCL, 1
        WAIT SCL, 1, 31744
        LDI  R0, 0
        INB  R0, SDA, 0
        DELAY TQ
        SET  SCL, 0
        XORI R0, 1
        TEST R0, 0              ; flag = SDA was low
        RET
; ------------------------------------------------------------ data
.data
; device descriptor
.byte 18, 1, 0x10, 0x01, 0, 0, 0, 8
.byte 0x09, 0x12, 0x02, 0x00, 0x00, 0x01, 0, 0, 0, 1
; configuration, interface (HID, no subclass/protocol), HID, endpoint 0x81
.byte 9, 2, 34, 0, 1, 1, 0, 0x80, 50
.byte 9, 4, 0, 0, 1, 3, 0, 0, 0
.byte 9, 0x21, 0x11, 0x01, 0, 1, 0x22, REPLEN, 0
.byte 7, 5, 0x81, 3, 8, 0, 10
; report descriptor: vendor page 0xFF00, 8-byte input and output reports
.byte 0x06, 0x00, 0xFF, 0x09, 0x01, 0xA1, 0x01, 0x15, 0x00, 0x26, 0xFF, 0x00
.byte 0x75, 0x08, 0x95, 0x08, 0x09, 0x01, 0x81, 0x02, 0x95, 0x08, 0x09, 0x01
.byte 0x91, 0x02, 0xC0
.byte 0                                                  ; pad to CMD = 80
.byte 0, 0, 0, 0, 0, 0, 0, 0                             ; CMD
.byte 0, 0, 0, 0, 0, 0, 0, 0                             ; RES
