; HDMI-CEC device (HDMI 1.4b, supplement 1 "Consumer Electronics
; Control"), logical address 4 (Playback Device 1), physical address
; 1.0.0.0. Written after the ISA was fixed.
;
; CEC is one open-drain wire shared by every device. A message is a
; start bit then blocks of 10 bits: 8 data bits MSB first, EOM (1 = last
; block), ACK. Bits are told apart by how long the line is held low: a
; 0 for 1.5 ms, a 1 for 0.6 ms, in a 2.4 ms bit. The follower samples
; 1.05 ms after the falling edge. A follower acknowledges a message
; addressed to it by holding the ACK bit low to 1.5 ms (a 0); for a
; broadcast the sense is inverted (a 0 rejects). An initiator waits for
; the line to be free for 7 bit periods, and as it sends each 1 bit
; checks the line: if another initiator holds it low (sending a 0), it has
; lost arbitration and stops, and retries later.
;
; This device:
;   ACKs every block of a message addressed to it; leaves broadcasts and
;   others' messages alone;
;   answers, to the initiator:
;     <Give OSD Name> 0x46         -> <Set OSD Name> 0x47 "PE"
;     <Give Device Power Status>   -> <Report Power Status> 0x90 0x00 (on)
;     <Get CEC Version> 0x9F       -> <CEC Version> 0x9E 0x05 (1.4)
;     <Give Physical Address> 0x83 -> broadcast <Report Physical Address>
;                                     0x84 0x10 0x00 0x04
;     any other directed opcode    -> <Feature Abort> 0x00 op 0x00
;   (never to a broadcast or to a Feature Abort, as the spec requires);
;   retries a send up to 5 times after a lost arbitration or a NACK.
;
; Pin: CEC = 0, open-drain (external pull-up). Times at 50 MHz:
; 1 ms = 50000 cycles; DELAY m, 2 = m x 1024 cycles.

.equ CEC, 0
.equ ME, 4
.equ BUF, 0                    ; received message, up to 16 blocks
.equ TXB, 16                   ; message to send
.equ TXLEN, 32
.equ RXLEN, 33
.equ TRY, 34
.equ ACKME, 35                 ; 1: ACK the blocks of the message being received
.equ CUR, 36

        SET  CEC, od, 1

; ------------------------------------------------------------------ receive
idle:   WAIT CEC, 0
rxsb:   WAIT CEC, 1, 163840       ; still low after 3.28 ms: a start bit
        BNE  idle                 ; rose sooner: not a start bit
        WAIT CEC, 1
        LDI  R2, BUF
        LDI  R0, 0
        STORE R0, ACKME
rxblk:  LDI  R1, 8                ; 8 data bits, MSB first
        LDI  R0, 0
rxb:    CALL rxbit
        BEQ  idle                 ; flag 1: line went quiet -- message abandoned
        LOOP rxb, R1
        STOREX R0, R2
        CMPI R2, BUF              ; header: is it for me?
        BNE  rxeom
        ANDI R0, 0x0F
        CMPI R0, ME
        BNE  rxeom
        LDI  R0, 1
        STORE R0, ACKME
rxeom:  LDI  R0, 0
        CALL rxbit                ; EOM into R0 bit 0
        BEQ  idle
        STORE R0, CUR
        WAIT CEC, 0, 229376       ; ACK bit's falling edge
        BEQ  idle
        LOAD R0, ACKME
        CMPI R0, 1
        BNE  rxna
        SET  CEC, 0               ; ACK: hold low to 1.5 ms
        DELAY 73, 2
        SET  CEC, 1
rxna:   WAIT CEC, 1
        ADDI R2, 1
        LOAD R0, CUR
        CMPI R0, 1
        BEQ  rxdone               ; EOM
        CMPI R2, BUF + 16
        BNE  rxblk
        JMP  idle                 ; too long
rxdone: STORE R2, RXLEN
        LOAD R0, ACKME
        CMPI R0, 1
        BNE  idle                 ; not addressed to me (broadcasts included)

; ------------------------------------------------------------------ answer
        CMPLTI R2, BUF + 2
        BEQ  idle                 ; header only: a poll
        LOAD R0, BUF              ; reply header: me -> the initiator
        SHIFT R0, R
        SHIFT R0, R
        SHIFT R0, R
        SHIFT R0, R
        ORI  R0, ME * 16
        STORE R0, TXB
        LOAD R1, BUF + 1          ; opcode
        CMPI R1, 0x46
        BEQ  osd
        CMPI R1, 0x8F
        BEQ  pwr
        CMPI R1, 0x9F
        BEQ  ver
        CMPI R1, 0x83
        BEQ  phys
        CMPI R1, 0x00
        BEQ  idle                 ; never abort a Feature Abort
        LDI  R0, 0x00             ; <Feature Abort> op, unrecognized opcode
        STORE R0, TXB + 1
        STORE R1, TXB + 2
        STORE R0, TXB + 3
        LDI  R0, 4
        JMP  send
osd:    LDI  R0, 0x47
        STORE R0, TXB + 1
        LDI  R0, 0x50             ; "P"
        STORE R0, TXB + 2
        LDI  R0, 0x45             ; "E"
        STORE R0, TXB + 3
        LDI  R0, 4
        JMP  send
pwr:    LDI  R0, 0x90
        STORE R0, TXB + 1
        LDI  R0, 0x00
        STORE R0, TXB + 2
        LDI  R0, 3
        JMP  send
ver:    LDI  R0, 0x9E
        STORE R0, TXB + 1
        LDI  R0, 0x05
        STORE R0, TXB + 2
        LDI  R0, 3
        JMP  send
phys:   LDI  R0, ME * 16 + 0x0F   ; broadcast
        STORE R0, TXB
        LDI  R0, 0x84
        STORE R0, TXB + 1
        LDI  R0, 0x10
        STORE R0, TXB + 2
        LDI  R0, 0x00
        STORE R0, TXB + 3
        LDI  R0, 0x04
        STORE R0, TXB + 4
        LDI  R0, 5

; ------------------------------------------------------------------ send
send:   STORE R0, TXLEN
        LDI  R0, 5
        STORE R0, TRY
again:                            ; signal free: 7 bit periods (16.8 ms) high
free:   WAIT CEC, 0, 851968
        BEQ  sfree                ; timed out: free
        WAIT CEC, 1               ; busy: wait it out and start counting again
        JMP  free
sfree:  SET  CEC, 0               ; start bit: 3.7 ms low, 4.5 ms in all
        DELAY 181, 2
        SET  CEC, 1
        DELAY 39, 2
        LDI  R2, TXB
tblk:   LOADX R0, R2
        LDI  R1, 8
tb:     CALL txbit
        BEQ  lost
        SHIFT R0, L
        LOOP tb, R1
        LOAD R0, TXLEN            ; EOM: 1 on the last block
        ADDI R0, TXB - 1
        LDI  R3, 0
        CMP  R2, R0
        BNE  teom
        LDI  R3, 0x80
teom:   MOV  R0, R3
        CALL txbit
        BEQ  lost
        LDI  R0, 0x80             ; ACK bit: send a 1, see what the line says
        CALL txack                ; R3 = line at the sample point
        LOAD R0, TXB
        ANDI R0, 0x0F
        CMPI R0, 0x0F
        BEQ  tbc
        CMPI R3, 0                ; directed: low = acknowledged
        BNE  nack
        JMP  tnext
tbc:    CMPI R3, 1                ; broadcast: high = nobody rejected it
        BNE  nack
tnext:  LOAD R0, TXLEN
        ADDI R0, TXB - 1
        CMP  R2, R0
        BEQ  idle                 ; sent
        ADDI R2, 1
        JMP  tblk
lost:   WAIT CEC, 1               ; another initiator won: let it finish
nack:   LOAD R0, TRY
        LDI  R1, 1
        SUB  R0, R1
        STORE R0, TRY
        CMPI R0, 0
        BNE  again
        JMP  idle

; ------------------------------------------------------------------ subroutines
        .org 280                  ; after the data bytes (words 256-274)

; rxbit: next bit into R0 bit 0 (R0 shifted left first). Flag 1: the line
; stayed high too long (4.6 ms), so the message is over.
rxbit:  WAIT CEC, 0, 229376
        BEQ  rxq
        DELAY 51, 2               ; sample at 1.05 ms
        SHIFT R0, L
        INB  R0, CEC, 0
        WAIT CEC, 1
        LDI  R3, 0
        TEST R3, 0                ; flag 0
        RET
rxq:    RET

; txbit: send R0 bit 7 as one CEC data bit. Flag 1: lost arbitration (a
; 1 sent but the line low at the sample point). Uses R3.
txbit:  SET  CEC, 0
        TEST R0, 7
        BEQ  tx1
        DELAY 73, 2               ; a 0: 1.5 ms low, 0.9 ms high
        SET  CEC, 1
        DELAY 44, 2
        LDI  R3, 0
        TEST R3, 0
        RET
tx1:    DELAY 29, 2               ; a 1: 0.6 ms low ...
        SET  CEC, 1
        DELAY 22, 2               ; ... sample at 1.05 ms
        LDI  R3, 0
        INB  R3, CEC, 0
        DELAY 66, 2               ; ... 2.4 ms in all
        XORI R3, 1
        TEST R3, 0                ; flag = line was low
        RET

; txack: the ACK bit as initiator: a 1, and R3 = the line at 1.05 ms.
txack:  SET  CEC, 0
        DELAY 29, 2
        SET  CEC, 1
        DELAY 22, 2
        LDI  R3, 0
        INB  R3, CEC, 0
        WAIT CEC, 1               ; a follower may still hold it to 1.5 ms
        DELAY 66, 2
        RET

.data
        .byte 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
        .byte 0, 0, 0, 0, 0
