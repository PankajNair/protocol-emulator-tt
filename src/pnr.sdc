# Placement and routing constraints: LibreLane's default SDC plus a tighter
# design-wide max transition, so repair leaves room for the difference
# between estimated and extracted parasitics (see config.json). Signoff
# STA uses the default SDC alone.
source $::env(FALLBACK_SDC)
set_max_transition 0.35 [current_design]
