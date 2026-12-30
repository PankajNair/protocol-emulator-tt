# Signoff STA constraints: LibreLane's default SDC unchanged, so max
# transition is checked against each library's own limits (pnr.sdc
# tightens it for placement and routing only).
source $::env(FALLBACK_SDC)
