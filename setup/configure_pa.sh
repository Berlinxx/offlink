#!/usr/bin/env bash
# ============================================================================
# OffLink — PulseAudio Configuration for Termux
# ============================================================================
# Configures PulseAudio with:
#   - module-sles-source   (Android OpenSL ES microphone backend)
#   - module-native-protocol-tcp  (local socket access)
#
# Usage:
#   bash setup/configure_pa.sh
#
# Supports both:
#   - Termux ($PREFIX/etc/pulse/default.pa)
#   - Proot/Ubuntu (/etc/pulse/default.pa)
# ============================================================================

set -euo pipefail

# ── Colors ────────────────────────────────────────────────────────────────
RED='\033[91m'
GREEN='\033[92m'
YELLOW='\033[93m'
BOLD='\033[1m'
NC='\033[0m' # No Color

info()  { printf "  ${GREEN}ℹ${NC} %s\n" "$*"; }
warn()  { printf "  ${YELLOW}⚠${NC}  %s\n" "$*"; }
error() { printf "  ${RED}❌${NC}  %s\n" "$*"; }
ok()    { printf "  ${GREEN}✅${NC} %s\n" "$*"; }
step()  { printf "\n  ${BOLD}─── %s ───${NC}\n" "$*"; }

# ── Detect environment ────────────────────────────────────────────────────
in_termux=false
in_proot=false

if [[ -n "${PREFIX:-}" && "$PREFIX" == /data/data/com.termux* ]]; then
    in_termux=true
    info "Detected: Termux (Android)"
elif [[ -f "/.proot-distro" ]] || [[ "${PROOT_PREFIX:-}" != "" ]]; then
    in_proot=true
    warn "Detected: Proot-distro (not Termux)"
elif [[ -d "/data/data/com.termux" ]]; then
    in_termux=true
    info "Detected: Termux (Android, via directory check)"
elif [[ "$(uname -o 2>/dev/null)" == "Android" ]]; then
    in_termux=true
    info "Detected: Termux (Android, via kernel)"
else
    in_proot=true
    warn "Detected: Native/Proot Linux (not Termux)"
fi

# ── Find the PulseAudio config file ──────────────────────────────────────
step "Locating PulseAudio config"

PA_CONF=""

# Order of preference:
# 1. $PREFIX/etc/pulse/default.pa  (Termux)
# 2. /etc/pulse/default.pa         (proot/Ubuntu)

if $in_termux && [[ -n "${PREFIX:-}" ]]; then
    candidate="$PREFIX/etc/pulse/default.pa"
    if [[ -f "$candidate" ]]; then
        PA_CONF="$candidate"
        info "Found Termux PulseAudio config: $PA_CONF"
    else
        warn "Termux PulseAudio config not found at $candidate"
    fi
fi

if [[ -z "$PA_CONF" ]] && [[ -f "/etc/pulse/default.pa" ]]; then
    PA_CONF="/etc/pulse/default.pa"
    info "Found system PulseAudio config: $PA_CONF"
fi

if [[ -z "$PA_CONF" ]]; then
    # Proot may not have /etc/pulse/default.pa — create it
    if $in_proot; then
        PA_CONF="/etc/pulse/default.pa"
        warn "No PulseAudio config found — creating $PA_CONF"
        info "This is normal in proot/Ubuntu. Creating minimal config."
        mkdir -p /etc/pulse 2>/dev/null || true
        # Write a minimal default.pa from PulseAudio's built-in defaults
        cat > "$PA_CONF" <<-'PAEOF'
#!/usr/bin/pulseaudio -nF
# Minimal PulseAudio config for OffLink (proot development)
.failover
load-module module-device-restore
load-module module-stream-restore
load-module module-card-restore
load-module module-augment-properties
load-module module-switch-on-port-available
load-module module-udev-detect
load-module module-native-protocol-unix
load-module module-default-device-restore
load-module module-always-sink
load-module module-null-sink sink_name=auto_null sink_properties='device.description="Dummy Output"'
load-module module-intended-roles
load-module module-suspend-on-idle
load-module module-position-event-sounds
load-module module-role-cork
load-module module-filter-heuristics
load-module module-filter-apply
PAEOF
        info "Created minimal default.pa at $PA_CONF"
    else
        error "PulseAudio config not found!"
        error "Install PulseAudio first:"
        error "  pkg install pulseaudio"
        exit 1
    fi
fi

# ── Check for duplicate module loads ─────────────────────────────────────
step "Checking existing configuration"

ADD_SLES=true
ADD_TCP=true

if grep -q "^load-module module-sles-source" "$PA_CONF" 2>/dev/null; then
    ok "module-sles-source already configured"
    ADD_SLES=false
else
    info "module-sles-source not found — will add"
fi

if grep -q "^load-module module-native-protocol-tcp" "$PA_CONF" 2>/dev/null; then
    ok "module-native-protocol-tcp already configured"
    ADD_TCP=false
else
    info "module-native-protocol-tcp not found — will add"
fi

# ── Append modules ───────────────────────────────────────────────────────
if $ADD_SLES || $ADD_TCP; then
    step "Appending to $PA_CONF"

    {
        echo ""
        echo "# ── OffLink intercom modules ──"
        if $ADD_SLES; then
            echo "load-module module-sles-source"
        fi
        if $ADD_TCP; then
            echo "load-module module-native-protocol-tcp auth-ip-acl=127.0.0.1"
        fi
    } >> "$PA_CONF"

    ok "Configuration updated"
fi

# ── Restart PulseAudio ───────────────────────────────────────────────────
step "Restarting PulseAudio"

# Kill existing server gracefully
if pulseaudio --kill 2>/dev/null; then
    info "PulseAudio server stopped"
else
    warn "No running PulseAudio server to stop"
fi

# Short wait for clean shutdown
sleep 0.5

# Start with new config
if pulseaudio --start --exit-idle-time=-1 2>/dev/null; then
    ok "PulseAudio started with new configuration"
else
    error "Failed to start PulseAudio"
    error "Try: pulseaudio --start --exit-idle-time=-1 2>&1"
    exit 1
fi

# Give modules time to initialize
sleep 1

# ── Verify ────────────────────────────────────────────────────────────────
step "Verifying configuration"

VERIFY_FAILED=false

# Check SLES source
if $in_termux; then
    if pactl list sources short 2>/dev/null | grep -qi sles; then
        ok "SLES audio source detected"
    else
        warn "SLES source not detected in source list"
        warn "This may mean microphone permission is not granted."
        warn "Run: termux-microphone-record -l"
        warn "Then check: pactl list sources short"
        # Not a hard fail — user may grant permission later
    fi
fi

# Check TCP module
if pactl list modules short 2>/dev/null | grep -qi "module-native-protocol-tcp"; then
    ok "TCP native protocol module loaded"
else
    warn "module-native-protocol-tcp not loaded"
    warn "This is required for local socket access from Python subprocess."
    warn "Check for errors: pulseaudio --start --exit-idle-time=-1 2>&1"
fi

# Overall status
step "Done"

if $in_termux; then
    ok "PulseAudio configured for OffLink on Termux!"
    info "Next step: Run python3 setup/env_check.py to verify"
else
    warn "PulseAudio configured in proot/Ubuntu."
    warn "module-sles-source was NOT loaded (it requires Termux/Android)."
    warn "Audio capture will use auto_null.monitor (loopback from null sink)."
    info "For full functionality, run this script on real Termux."
fi

exit 0
