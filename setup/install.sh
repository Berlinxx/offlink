#!/bin/bash
# ============================================================================
# OffLink — One-command Installer
# ============================================================================
# Installs all dependencies, configures PulseAudio, and verifies the
# environment for OffLink P2P Voice Intercom on Termux.
#
# Usage:
#   bash setup/install.sh            # Full install (requires internet)
#   bash setup/install.sh --local    # Offline mode (skip pkg/pip install)
#   bash setup/install.sh --no-update  # Skip pkg upgrade (faster)
#   bash setup/install.sh --help     # Show usage
# ============================================================================

set -euo pipefail

# ── Config ────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OFFLINK_HOME="${OFFLINK_HOME:-$HOME/offlink}"

# ── Colors ────────────────────────────────────────────────────────────────
RED='\033[91m'
GREEN='\033[92m'
YELLOW='\033[93m'
BOLD='\033[1m'
NC='\033[0m'

info()   { printf "  ${GREEN}ℹ${NC} %s\n" "$*"; }
warn()   { printf "  ${YELLOW}⚠${NC}  %s\n" "$*"; }
error()  { printf "  ${RED}❌${NC}  %s\n" "$*"; }
ok()     { printf "  ${GREEN}✅${NC} %s\n" "$*"; }
step()   { printf "\n  ${BOLD}─── %s ───${NC}\n" "$*"; }

# ── Usage ─────────────────────────────────────────────────────────────────
usage() {
    cat <<-'USAGE'
OffLink Installer — One-command setup for Termux

USAGE:
    bash setup/install.sh [OPTIONS]

OPTIONS:
    --local         Offline mode — skip pkg update, pkg install,
                    and pip install. Use current project directory.
    --no-update     Skip pkg upgrade (still installs packages).
    --help          Show this help message.

EXAMPLES:
    bash setup/install.sh              # Fresh install
    bash setup/install.sh --local      # Already have deps
    bash setup/install.sh --no-update  # Quick reinstall

ENVIRONMENT:
    OFFLINK_HOME    Where OffLink lives (default: $HOME/offlink)
USAGE
    exit 0
}

# ── Parse args ────────────────────────────────────────────────────────────
LOCAL_MODE=false
NO_UPDATE=false

for arg in "$@"; do
    case "$arg" in
        --local)     LOCAL_MODE=true ;;
        --no-update) NO_UPDATE=true ;;
        --help)      usage ;;
        *) error "Unknown option: $arg"; usage ;;
    esac
done

# ── Detect environment ────────────────────────────────────────────────────
step "Environment"

IN_TERMUX=false
if [[ -n "${PREFIX:-}" && "$PREFIX" == /data/data/com.termux* ]] || \
   [[ -d "/data/data/com.termux" ]] || \
   [[ "$(uname -o 2>/dev/null)" == "Android" ]]; then
    IN_TERMUX=true
    ok "Termux (Android) detected"
else
    warn "Not running in Termux — some features may be unavailable"
    warn "OffLink is designed for Termux on Android."
fi

# ── Step 1: Package manager update ──────────────────────────────────────
step "1/8: System packages"

if $LOCAL_MODE; then
    info "Local mode — skipping package installation"
elif $IN_TERMUX; then
    if ! $NO_UPDATE; then
        info "Running pkg update..."
        pkg update -y || warn "pkg update failed (proceeding anyway)"
        ok "Package list updated"
    else
        info "Skipping pkg update (--no-update)"
    fi

    info "Installing Python, PulseAudio, and dependencies..."
    pkg install -y python pulseaudio termux-api libopus 2>&1 | tail -5
    ok "System packages installed"
else
    warn "Not Termux — skipping pkg install"
    info "Install Python, PulseAudio, and libopus manually for your distro"
fi

# ── Step 2: Python packages ──────────────────────────────────────────────
step "2/8: Python packages"

if $LOCAL_MODE; then
    info "Local mode — skipping pip install"
else
    info "Installing Python dependencies..."
    pip install opuslib-next pyyaml zeroconf aiohttp 2>&1 | tail -3
    ok "Python packages installed"
fi

# ── Step 3: Copy project files ───────────────────────────────────────────
step "3/8: OffLink files"

if $LOCAL_MODE; then
    # In local mode, use the current directory (already present)
    OFFLINK_HOME="$PROJECT_DIR"
    ok "Using local project directory: $OFFLINK_HOME"
else
    # Fresh install — copy from setup location to OFFLINK_HOME
    if [[ "$PROJECT_DIR" != "$OFFLINK_HOME" ]]; then
        info "Copying OffLink to $OFFLINK_HOME..."
        mkdir -p "$OFFLINK_HOME"
        cp -r "$PROJECT_DIR"/* "$OFFLINK_HOME/"
        ok "Files copied to $OFFLINK_HOME"
    else
        ok "Already at OFFLINK_HOME: $OFFLINK_HOME"
    fi
fi

# ── Step 4: Configure PulseAudio ─────────────────────────────────────────
step "4/8: PulseAudio configuration"

PA_SCRIPT="$OFFLINK_HOME/setup/configure_pa.sh"
if [[ -f "$PA_SCRIPT" ]]; then
    info "Running PulseAudio configuration..."
    bash "$PA_SCRIPT" || warn "PulseAudio config had warnings (see above)"
    ok "PulseAudio configured"
else
    warn "configure_pa.sh not found at $PA_SCRIPT"
    warn "Skipping PulseAudio configuration"
fi

# ── Step 5: Create default config ────────────────────────────────────────
step "5/8: Default configuration"

CONFIG_DIR="$HOME/.offlink"
CONFIG_FILE="$CONFIG_DIR/config.yaml"

if [[ -f "$CONFIG_FILE" ]]; then
    ok "Config already exists at $CONFIG_FILE (not overwriting)"
else
    mkdir -p "$CONFIG_DIR"
    cp "$OFFLINK_HOME/setup/config.yaml" "$CONFIG_FILE"

    # Generate a unique rider name
    UUID_HASH="rider-$(uuidgen 2>/dev/null | cut -c1-8 || date +%s | md5sum | head -c8)"
    # Use platform-independent fallback
    if command -v uuidgen &>/dev/null; then
        RIDER_NAME="rider-$(uuidgen | cut -c1-8)"
    elif command -v python3 &>/dev/null; then
        RIDER_NAME="rider-$(python3 -c 'import uuid; print(str(uuid.uuid4())[:8])')"
    else
        RIDER_NAME="rider-$(date +%s | sha256sum 2>/dev/null | head -c8 || echo "00000001")"
    fi

    # Replace placeholder with generated name
    sed -i "s/name: \"rider1\"/name: \"$RIDER_NAME\"/" "$CONFIG_FILE"
    ok "Config created at $CONFIG_FILE with name: $RIDER_NAME"
fi

# ── Step 6: Create launcher script ───────────────────────────────────────
step "6/8: Launcher script"

LAUNCHER="$HOME/.offlink/offlink.sh"
if [[ -f "$LAUNCHER" ]] && ! $LOCAL_MODE; then
    ok "Launcher already exists at $LAUNCHER (not overwriting)"
else
    cat > "$LAUNCHER" <<-'LAUNCHER_EOF'
#!/bin/bash
# OffLink Launcher — start the intercom
# Source: ~/.offlink/offlink.sh
set -euo pipefail

OFFLINK_HOME="${OFFLINK_HOME:-$HOME/offlink}"
CONFIG="$HOME/.offlink/config.yaml"

# Start PulseAudio if not running
pulseaudio --start --exit-idle-time=-1 2>/dev/null || true
sleep 0.5

# Run env check (optional, shows warnings)
python3 "$OFFLINK_HOME/setup/env_check.py" 2>/dev/null || true

# Launch OffLink
cd "$OFFLINK_HOME"
exec python3 -m offlink.main --config "$CONFIG" "$@"
LAUNCHER_EOF
    chmod +x "$LAUNCHER"
    ok "Launcher created at $LAUNCHER"
fi

# ── Step 7: Wake-lock integration ─────────────────────────────────────────
step "7/8: Wake-lock (optional)"

if $IN_TERMUX; then
    if command -v termux-wake-lock &>/dev/null; then
        info "Wake-lock available — creating integration script"
        WAKE_SCRIPT="$HOME/.offlink/wake.sh"
        if [[ ! -f "$WAKE_SCRIPT" ]]; then
            cat > "$WAKE_SCRIPT" <<-'WAKE_EOF'
#!/bin/bash
# OffLink Wake-lock Manager
# Prevents Android from sleeping while OffLink is active.
# Usage: bash ~/.offlink/wake.sh on|off
set -euo pipefail
case "${1:-}" in
    on)  termux-wake-lock && echo "Wake-lock acquired" ;;
    off) termux-wake-unlock && echo "Wake-lock released" ;;
    *)   echo "Usage: $0 on|off" ;;
esac
WAKE_EOF
            chmod +x "$WAKE_SCRIPT"
            ok "Wake-lock script created at $WAKE_SCRIPT"
            info "Run 'bash ~/.offlink/wake.sh on' before launching OffLink"
        else
            ok "Wake-lock script already exists (not overwriting)"
        fi
    else
        info "termux-wake-lock not available (install termux-api package)"
    fi
else
    info "Wake-lock integration skipped (not Termux)"
fi

# ── Step 8: Environment verification ─────────────────────────────────────
step "8/8: Verify installation"

ENV_CHECK="$OFFLINK_HOME/setup/env_check.py"
if [[ -f "$ENV_CHECK" ]]; then
    info "Running environment check..."
    python3 "$ENV_CHECK" || warn "Environment check had warnings (see above)"
    ok "Environment check completed"
else
    warn "env_check.py not found at $ENV_CHECK — skipping verification"
fi

# ── Done ──────────────────────────────────────────────────────────────────
step "Installation complete"

cat <<-'SUMMARY'

  ██████╗ ███████╗███████╗██╗     ██╗███╗   ██╗██╗  ██╗
  ██╔══██╗██╔════╝██╔════╝██║     ██║████╗  ██║██║ ██╔╝
  ██████╔╝█████╗  █████╗  ██║     ██║██╔██╗ ██║█████╔╝
  ██╔══██╗██╔══╝  ██╔══╝  ██║     ██║██║╚██╗██║██╔═██╗
  ██║  ██║██║     ██║     ███████╗██║██║ ╚████║██║  ██╗
  ╚═╝  ╚═╝╚═╝     ╚═╝     ╚══════╝╚═╝╚═╝  ╚═══╝╚═╝  ╚═╝

  P2P Voice Intercom for Termux

SUMMARY

echo "  ${BOLD}Install location:${NC}    $OFFLINK_HOME"
echo "  ${BOLD}Config:${NC}            $CONFIG_FILE"
echo "  ${BOLD}Launcher:${NC}          $LAUNCHER"
echo ""

echo "  ${BOLD}Next steps:${NC}"
echo "  1. Edit config:        nano $CONFIG_FILE"
echo "  2. Launch OffLink:     bash $LAUNCHER"
echo "  3. Run diagnostics:    python3 $OFFLINK_HOME/setup/env_check.py"
echo ""

if $IN_TERMUX; then
    echo "  ${YELLOW}${BOLD}📱 Termux tips:${NC}${NC}"
    echo "  - Keep OffLink running in background:"
    echo "    bash ~/.offlink/wake.sh on"
    echo "    bash $LAUNCHER"
    echo ""
fi

echo "  ${GREEN}${BOLD}Happy talking! 🎙️${NC}${NC}"
echo ""