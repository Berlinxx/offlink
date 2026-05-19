#!/usr/bin/env python3
"""OffLink — PulseAudio Environment Check

Sequentially verifies PulseAudio installation, server status,
SLES source module, available sources, and audio capture.

Exit code: 0 if all critical checks pass, non-zero otherwise.
"""

import subprocess
import sys
import shutil
import time
import os


# ── ANSI helpers ──────────────────────────────────────────────────────────

def _green(s: str) -> str:
    return f"\033[92m{s}\033[0m"


def _red(s: str) -> str:
    return f"\033[91m{s}\033[0m"


def _yellow(s: str) -> str:
    return f"\033[93m{s}\033[0m"


def _bold(s: str) -> str:
    return f"\033[1m{s}\033[0m"


# ── Environment detection ────────────────────────────────────────────────

def _in_termux() -> bool:
    """Detect if we're running in native Termux (Android) vs proot/Ubuntu."""
    # Termux always sets $PREFIX to its own prefix path
    prefix = os.environ.get("PREFIX", "")
    if prefix.startswith("/data/data/com.termux"):
        return True
    # Fallback: check directory existence
    if os.path.exists("/data/data/com.termux"):
        return True
    # Fallback: check kernel
    try:
        result = subprocess.run(
            ["uname", "-o"], capture_output=True, text=True, timeout=5
        )
        if "Android" in result.stdout.strip():
            return True
    except Exception:
        pass
    return False


def _in_termux_proot_distro() -> bool:
    """Detect if running inside a proot-distro (Ubuntu/Debian under Termux)."""
    # proot-distro sets $PROOT_PREFIX or has .proot marker
    if os.environ.get("PROOT_PREFIX"):
        return True
    # Also check for the marker file created by proot-distro
    if os.path.exists("/.proot-distro"):
        return True
    # Check if we're in Termux proot by looking at /proc/1/comm
    try:
        result = subprocess.run(
            ["cat", "/proc/1/comm"], capture_output=True, text=True, timeout=5
        )
        if "proot" in result.stdout.lower():
            return True
    except Exception:
        pass
    return False


# ── Check runner ─────────────────────────────────────────────────────────

def _check(
    step: str,
    desc: str,
    cmd: str,
    success_str: str | None = None,
    critical: bool = True,
) -> bool:
    """Run a shell command and evaluate success.

    Args:
        step: Display label (e.g. "1/5").
        desc: Human-readable description.
        cmd: Shell command to run.
        success_str: If set, check for this string in stdout+stderr.
        critical: If False, failure is a warning, not an error.

    Returns:
        True if check passed, False otherwise.
    """
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        combined = (result.stdout or "") + (result.stderr or "")

        if success_str:
            ok = success_str in combined
        else:
            ok = result.returncode == 0

        prefix = _bold(f"{step}:")
        if ok:
            print(f"  {_green('✅')} {prefix} {desc}")
            return True
        if critical:
            print(f"  {_red('❌')}  {prefix} {desc}")
        else:
            print(f"  {_yellow('⚠️')}  {prefix} {desc}")
        if combined.strip():
            # Show first 200 chars of output on failure
            for line in combined.strip().splitlines()[:3]:
                print(f"     {line[:200]}")
        return False

    except subprocess.TimeoutExpired:
        msg = f"timed out after 15s"
        prefix = _bold(f"{step}:")
        if critical:
            print(f"  {_red('❌')}  {prefix} {desc} — {msg}")
        else:
            print(f"  {_yellow('⚠️')}  {prefix} {desc} — {msg}")
        return False
    except Exception as e:
        prefix = _bold(f"{step}:")
        if critical:
            print(f"  {_red('❌')}  {prefix} {desc} — {e}")
        else:
            print(f"  {_yellow('⚠️')}  {prefix} {desc} — {e}")
        return False


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> int:
    print(f"\n  {_bold('🔍 OffLink — PulseAudio Environment Check')}\n")

    in_termux = _in_termux()
    in_proot = _in_termux_proot_distro() or (not in_termux and os.path.exists("/etc"))

    if in_termux:
        print(f"  {_green('📱')} Environment: {_bold('Termux (Android)')}")
    elif in_proot:
        print(f"  {_yellow('💻')} Environment: {_bold('Proot/Ubuntu')} (no real audio hardware — some checks will warn)")
    else:
        print(f"  {_yellow('💻')} Environment: {_bold('Native Linux')} (not Termux)")

    print()

    passed = 0
    failed = 0
    warned = 0

    # ── Check 1: PulseAudio binary ───────────────────────────────────
    print(f"  {_bold('─── Check 1: PulseAudio Binary ───')}")
    if _check("1/5", "pulseaudio binary found in PATH", "which pulseaudio"):
        passed += 1
    else:
        failed += 1
    print()

    # ── Check 2: PulseAudio server ───────────────────────────────────
    print(f"  {_bold('─── Check 2: PulseAudio Server ───')}")
    pa_ok = _check(
        "2/5",
        "PulseAudio server is running",
        "pulseaudio --start --exit-idle-time=-1 2>/dev/null; sleep 0.5; pactl info 2>&1",
        success_str="Server Name:",
    )
    if pa_ok:
        passed += 1
    else:
        failed += 1
    print()

    # ── Check 3: SLES source module ──────────────────────────────────
    print(f"  {_bold('─── Check 3: SLES Source Module ───')}")
    try:
        sles_result = subprocess.run(
            "pactl load-module module-sles-source 2>&1",
            shell=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        sles_output = (sles_result.stdout or "") + (sles_result.stderr or "")
        sles_ok = sles_result.returncode == 0
    except Exception as e:
        sles_ok = False
        sles_output = str(e)

    if sles_ok:
        print(f"  {_green('✅')} {_bold('3/5:')} SLES source module loaded successfully")
        passed += 1
    elif "RECORD_AUDIO" in sles_output or "refused" in sles_output.lower():
        print(f"  {_red('❌')}  {_bold('3/5:')} Microphone permission denied")
        print(f"     {_bold('🔧 Fix:')}")
        print(f"       1. Install Termux:API from F-Droid:")
        print(f"          https://f-droid.org/packages/com.termux.api/")
        print(f"       2. Install the Termux:API package:")
        print(f"          pkg install termux-api")
        print(f"       3. Grant microphone permission:")
        print(f"          termux-microphone-record -l")
        print(f"          (If prompted, grant permission in Android settings)")
        print(f"       4. Verify permission:")
        print(f"          termux-microphone-record -q")
        failed += 1
    elif not in_termux:
        # proot or native Linux — module-sles-source is Termux-specific
        print(f"  {_yellow('⚠️')}  {_bold('3/5:')} SLES source not available (expected outside Termux)")
        print(f"     module-sles-source is a Termux-specific PulseAudio module")
        print(f"     that uses Android's OpenSL ES backend for microphone access.")
        print(f"     {_bold('This is expected in proot/Ubuntu — will work on real Termux.')}")
        warned += 1
    elif "initialization failed" in sles_output.lower() or "not found" in sles_output.lower():
        print(f"  {_yellow('⚠️')}  {_bold('3/5:')} SLES source module failed to load")
        print(f"     {sles_output.strip()[:150]}")
        print(f"     {_bold('🔧 Fix:')} Ensure pulseaudio is properly installed:")
        print(f"     pkg install pulseaudio")
        warned += 1
    else:
        print(f"  {_yellow('⚠️')}  {_bold('3/5:')} SLES source module — unexpected error")
        print(f"     {sles_output.strip()[:200]}")
        warned += 1
    print()

    # ── Check 4: Audio sources ───────────────────────────────────────
    print(f"  {_bold('─── Check 4: Audio Sources ───')}")
    try:
        src_result = subprocess.run(
            "pactl list sources short 2>&1",
            shell=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        src_output = (src_result.stdout or "") + (src_result.stderr or "")
        sources = [l for l in src_output.strip().split("\n") if l.strip()]
        num_sources = len(sources)
    except Exception as e:
        num_sources = 0
        src_output = str(e)

    if num_sources >= 1:
        print(f"  {_green('✅')} {_bold('4/5:')} Audio sources available ({num_sources} source(s))")
        for src in sources[:3]:
            print(f"       {src.strip()}")
        passed += 1
    else:
        # No sources — this is a hard fail even in proot
        print(f"  {_red('❌')}  {_bold('4/5:')} No audio sources available")
        if src_output.strip():
            print(f"     {src_output.strip()[:200]}")
        failed += 1
    print()

    # ── Check 5: Audio capture ───────────────────────────────────────
    print(f"  {_bold('─── Check 5: Audio Capture ───')}")
    try:
        cap_result = subprocess.run(
            "timeout 1 parec --rate=16000 --channels=1 --format=s16le --raw 2>/dev/null | wc -c",
            shell=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        bytes_captured = int((cap_result.stdout or "").strip() or 0)
    except Exception as e:
        bytes_captured = -1
        cap_error = str(e)

    if bytes_captured > 0:
        print(f"  {_green('✅')} {_bold('5/5:')} Audio capture working ({bytes_captured} bytes in 1s)")
        passed += 1
    elif bytes_captured == 0:
        if not in_termux:
            print(f"  {_yellow('⚠️')}  {_bold('5/5:')} Audio capture returned 0 bytes (expected in proot)")
            print(f"     No real microphone hardware available in proot/Ubuntu.")
            print(f"     {_bold('Will work on real Termux with mic permission.')}")
            warned += 1
        else:
            print(f"  {_red('❌')}  {_bold('5/5:')} Audio capture returned 0 bytes")
            print(f"     {_bold('🔧 Fix:')}")
            print(f"       1. Ensure microphone permission is granted")
            print(f"       2. Try: termux-microphone-record -l")
            print(f"       3. Restart PulseAudio: pulseaudio -k && pulseaudio --start")
            failed += 1
    else:
        # bytes_captured == -1 (error)
        if not in_termux:
            print(f"  {_yellow('⚠️')}  {_bold('5/5:')} Audio capture failed — {cap_error} (expected in proot)")
            warned += 1
        else:
            print(f"  {_red('❌')}  {_bold('5/5:')} Audio capture failed — {cap_error}")
            failed += 1
    print()

    # ── Summary ──────────────────────────────────────────────────────
    total = passed + failed + warned
    print(f"  {_bold('─' * 36)}")
    print(f"  {_bold('📊 Summary')}")
    print(f"     {_green(f'✅ Passed: {passed}')}")
    if warned:
        print(f"     {_yellow(f'⚠️  Warnings: {warned}')}")
    if failed:
        print(f"     {_red(f'❌  Failed: {failed}')}")
    print(f"     Total checks: {total}")
    print()

    if failed == 0:
        if warned > 0:
            print(f"  {_yellow('⚠️')}  All critical checks {_bold('PASSED')} ({warned} warning(s))")
            print(f"     {_bold('Hint:')} Run on real Termux for full audio functionality.")
        else:
            print(f"  {_green('✅')} All checks {_bold('PASSED')} — PulseAudio environment is ready!")
        return 0
    else:
        print(f"  {_red('❌')}  {failed} critical check(s) {_bold('FAILED')} — please fix and re-run")
        return 1


if __name__ == "__main__":
    sys.exit(main())
