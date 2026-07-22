#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════╗
║          Pi Bot Server - Raspberry Pi 3B Bot Manager            ║
║                  Single-File Production Script                   ║
║              Author: Generated for Raspberry Pi OS              ║
╚══════════════════════════════════════════════════════════════════╝

Usage:
    python3 pi_bot_server.py [--port 8080] [--host 0.0.0.0] [--setup]

Options:
    --setup     Run full system setup (install dependencies, configure ZRAM)
    --port      Web dashboard port (default: 8080)
    --host      Host to bind (default: 0.0.0.0)
"""

# ─────────────────────────────────────────────────────────────────
# SECTION 1: STDLIB IMPORTS (always available)
# ─────────────────────────────────────────────────────────────────
import os
import sys
import time
import json
import shlex
import signal
import shutil
import hashlib
import logging
import argparse
import platform
import tempfile
import textwrap
import threading
import subprocess
from pathlib import Path
from datetime import datetime
from collections import deque
from typing import Dict, List, Optional, Any

# ─────────────────────────────────────────────────────────────────
# SECTION 2: CONFIGURATION
# ─────────────────────────────────────────────────────────────────
VERSION = "2.0.0"
BASE_DIR = Path.home() / ".pi_bot_server"
BOTS_DIR = BASE_DIR / "bots"
LOGS_DIR = BASE_DIR / "logs"
CONFIG_FILE = BASE_DIR / "config.json"
PID_FILE = BASE_DIR / "server.pid"
MAX_LOG_LINES = 500
TEMP_CRITICAL = 80.0   # °C – suspend bots above this
TEMP_WARNING  = 70.0   # °C – warn above this
LOG_RING: Dict[str, deque] = {}   # bot_name → deque of log lines
BOT_PROCESSES: Dict[str, subprocess.Popen] = {}
BOT_LOCK = threading.Lock()

# ─────────────────────────────────────────────────────────────────
# SECTION 3: LOGGING SETUP
# ─────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger("pi_bot_server")

# ─────────────────────────────────────────────────────────────────
# SECTION 4: DEPENDENCY BOOTSTRAP
# ─────────────────────────────────────────────────────────────────
REQUIRED_PACKAGES = ["flask", "psutil"]

def _pip_install(packages: List[str]) -> bool:
    """Install pip packages quietly."""
    try:
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages"] + packages
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return result.returncode == 0
    except Exception as e:
        log.error(f"pip install failed: {e}")
        return False

def ensure_python_deps():
    """Check and install required Python packages."""
    missing = []
    for pkg in REQUIRED_PACKAGES:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        log.info(f"Installing missing packages: {missing}")
        if not _pip_install(missing):
            log.error("Failed to install dependencies. Install manually: pip3 install flask psutil")
            sys.exit(1)
        log.info("Packages installed successfully.")

ensure_python_deps()

# Now safe to import
import psutil
from flask import (Flask, render_template_string, request, jsonify,
                   redirect, url_for, send_from_directory)
from werkzeug.utils import secure_filename

# ─────────────────────────────────────────────────────────────────
# SECTION 5: SYSTEM SETUP (--setup flag)
# ─────────────────────────────────────────────────────────────────
def run_cmd(cmd: str, sudo: bool = False, timeout: int = 300) -> tuple[int, str, str]:
    """Run a shell command, return (returncode, stdout, stderr)."""
    if sudo:
        cmd = "sudo " + cmd
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)

def setup_zram():
    """Configure ZRAM for 1GB RAM optimization."""
    log.info("⚙ Configuring ZRAM...")
    # Check if zram is already active
    code, out, _ = run_cmd("lsmod | grep zram")
    if "zram" not in out:
        run_cmd("modprobe zram", sudo=True)

    # Configure zram0 with 512MB compressed swap
    cmds = [
        "echo 512M | sudo tee /sys/block/zram0/disksize",
        "sudo mkswap /sys/block/zram0",
        "sudo swapon /sys/block/zram0 -p 100",
    ]
    for c in cmds:
        code, out, err = run_cmd(c)
        if code != 0:
            log.warning(f"ZRAM step failed (may already be set): {err}")

    # Make persistent via /etc/rc.local check
    rc_local = Path("/etc/rc.local")
    zram_snippet = (
        "# ZRAM setup by pi_bot_server\n"
        "modprobe zram\n"
        "echo 512M > /sys/block/zram0/disksize\n"
        "mkswap /sys/block/zram0\n"
        "swapon /sys/block/zram0 -p 100\n"
    )
    try:
        content = rc_local.read_text() if rc_local.exists() else "#!/bin/sh -e\nexit 0\n"
        if "pi_bot_server" not in content:
            new_content = content.replace("exit 0", zram_snippet + "\nexit 0")
            tmp = Path(tempfile.mktemp())
            tmp.write_text(new_content)
            run_cmd(f"cp {tmp} /etc/rc.local", sudo=True)
            run_cmd("chmod +x /etc/rc.local", sudo=True)
            tmp.unlink(missing_ok=True)
    except Exception as e:
        log.warning(f"Could not make ZRAM persistent: {e}")

    # Set swappiness for better performance
    run_cmd("sysctl vm.swappiness=80", sudo=True)
    log.info("✅ ZRAM configured (512MB compressed swap)")

def setup_system():
    """Full system setup: updates, tools, ZRAM."""
    log.info("🚀 Starting system setup for Raspberry Pi 3B...")

    # 1. System update
    log.info("📦 Updating system packages...")
    run_cmd("apt-get update -qq", sudo=True, timeout=600)
    run_cmd("apt-get install -y -qq curl wget git python3-pip", sudo=True, timeout=600)

    # 2. Install Node.js + PM2 (for reference; we use our own process manager)
    log.info("📦 Installing Node.js + PM2...")
    code, _, _ = run_cmd("which node")
    if code != 0:
        run_cmd("curl -fsSL https://deb.nodesource.com/setup_lts.x | sudo -E bash -", timeout=120)
        run_cmd("apt-get install -y nodejs", sudo=True, timeout=300)
    run_cmd("npm install -g pm2 --quiet", sudo=True, timeout=120)

    # 3. Install Docker (optional)
    log.info("🐳 Installing Docker...")
    code, _, _ = run_cmd("which docker")
    if code != 0:
        run_cmd("curl -fsSL https://get.docker.com | sh", timeout=300)
        run_cmd(f"usermod -aG docker {os.getenv('USER', 'pi')}", sudo=True)

    # 4. ZRAM
    setup_zram()

    # 5. Python deps
    log.info("🐍 Installing Python dependencies...")
    _pip_install(["flask", "psutil", "requests"])

    # 6. Create working directories
    for d in [BASE_DIR, BOTS_DIR, LOGS_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    log.info("✅ System setup complete! Run without --setup to start the server.")

# ─────────────────────────────────────────────────────────────────
# SECTION 6: HARDWARE MONITORING
# ─────────────────────────────────────────────────────────────────
def get_cpu_temp() -> float:
    """Read CPU temperature from Raspberry Pi thermal zone."""
    paths = [
        "/sys/class/thermal/thermal_zone0/temp",
        "/sys/devices/virtual/thermal/thermal_zone0/temp",
    ]
    for p in paths:
        try:
            raw = Path(p).read_text().strip()
            return float(raw) / 1000.0
        except Exception:
            pass
    # Fallback: try vcgencmd
    try:
        out = subprocess.check_output(["vcgencmd", "measure_temp"],
                                      stderr=subprocess.DEVNULL, text=True)
        return float(out.split("=")[1].replace("'C", ""))
    except Exception:
        return 0.0

def get_system_stats() -> dict:
    """Collect comprehensive system statistics."""
    temp = get_cpu_temp()
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    cpu_freq = psutil.cpu_freq()

    # Per-core CPU usage
    per_cpu = psutil.cpu_percent(interval=0.1, percpu=True)

    return {
        "timestamp": datetime.now().isoformat(),
        "cpu": {
            "percent": psutil.cpu_percent(interval=0.1),
            "per_core": per_cpu,
            "cores": psutil.cpu_count(),
            "freq_mhz": round(cpu_freq.current, 1) if cpu_freq else 0,
            "freq_max": round(cpu_freq.max, 1) if cpu_freq else 0,
        },
        "temperature": {
            "celsius": round(temp, 1),
            "status": "critical" if temp >= TEMP_CRITICAL else
                      "warning" if temp >= TEMP_WARNING else "ok",
        },
        "memory": {
            "total_mb": round(vm.total / 1024**2, 1),
            "used_mb": round(vm.used / 1024**2, 1),
            "available_mb": round(vm.available / 1024**2, 1),
            "percent": vm.percent,
        },
        "swap": {
            "total_mb": round(swap.total / 1024**2, 1),
            "used_mb": round(swap.used / 1024**2, 1),
            "percent": swap.percent,
        },
        "disk": {
            "total_gb": round(disk.total / 1024**3, 2),
            "used_gb": round(disk.used / 1024**3, 2),
            "free_gb": round(disk.free / 1024**3, 2),
            "percent": disk.percent,
        },
        "network": {
            "bytes_sent_mb": round(net.bytes_sent / 1024**2, 2),
            "bytes_recv_mb": round(net.bytes_recv / 1024**2, 2),
        },
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
        "load_avg": list(os.getloadavg()),
    }

# ─────────────────────────────────────────────────────────────────
# SECTION 7: PROCESS (BOT) MANAGER
# ─────────────────────────────────────────────────────────────────
def _stream_bot_logs(name: str, proc: subprocess.Popen):
    """Background thread: stream bot stdout+stderr into ring buffer."""
    if name not in LOG_RING:
        LOG_RING[name] = deque(maxlen=MAX_LOG_LINES)
    try:
        for line in iter(proc.stdout.readline, ""):
            ts = datetime.now().strftime("%H:%M:%S")
            LOG_RING[name].append(f"[{ts}] {line.rstrip()}")
    except Exception:
        pass

def bot_start(name: str, script_path: str, python_bin: str = None) -> dict:
    """Start a bot script as a background subprocess."""
    with BOT_LOCK:
        if name in BOT_PROCESSES:
            proc = BOT_PROCESSES[name]
            if proc.poll() is None:
                return {"success": False, "message": f"Bot '{name}' is already running (PID {proc.pid})"}
        py = python_bin or sys.executable
        script = Path(script_path)
        if not script.exists():
            return {"success": False, "message": f"Script not found: {script_path}"}
        log_file = LOGS_DIR / f"{name}.log"
        try:
            proc = subprocess.Popen(
                [py, str(script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=str(script.parent),
            )
            BOT_PROCESSES[name] = proc
            LOG_RING[name] = deque(maxlen=MAX_LOG_LINES)
            LOG_RING[name].append(f"[{datetime.now().strftime('%H:%M:%S')}] ▶ Bot started (PID {proc.pid})")
            t = threading.Thread(target=_stream_bot_logs, args=(name, proc), daemon=True)
            t.start()
            log.info(f"Bot '{name}' started: PID={proc.pid}")
            return {"success": True, "message": f"Bot '{name}' started", "pid": proc.pid}
        except Exception as e:
            return {"success": False, "message": str(e)}

def bot_stop(name: str) -> dict:
    """Stop a running bot."""
    with BOT_LOCK:
        proc = BOT_PROCESSES.get(name)
        if not proc:
            return {"success": False, "message": f"Bot '{name}' not found"}
        if proc.poll() is not None:
            return {"success": False, "message": f"Bot '{name}' is already stopped"}
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            if name in LOG_RING:
                LOG_RING[name].append(f"[{datetime.now().strftime('%H:%M:%S')}] ⏹ Bot stopped")
            log.info(f"Bot '{name}' stopped")
            return {"success": True, "message": f"Bot '{name}' stopped"}
        except Exception as e:
            return {"success": False, "message": str(e)}

def bot_restart(name: str) -> dict:
    """Restart a bot (stop then start with same script)."""
    with BOT_LOCK:
        proc = BOT_PROCESSES.get(name)
        script_path = None
        if proc:
            try:
                script_path = proc.args[1] if isinstance(proc.args, list) else None
            except Exception:
                pass
    stop_result = bot_stop(name)
    time.sleep(0.5)
    if script_path:
        return bot_start(name, script_path)
    return {"success": False, "message": "Cannot restart: script path unknown. Stop & start manually."}

def get_all_bots() -> List[dict]:
    """Return status of all known bots."""
    result = []
    with BOT_LOCK:
        for name, proc in BOT_PROCESSES.items():
            running = proc.poll() is None
            pid = proc.pid if running else None
            # Get script path
            try:
                script = proc.args[1] if isinstance(proc.args, list) else "unknown"
            except Exception:
                script = "unknown"
            result.append({
                "name": name,
                "status": "running" if running else "stopped",
                "pid": pid,
                "script": script,
                "log_lines": len(LOG_RING.get(name, [])),
            })
    # Also list saved bot scripts not yet started
    for f in BOTS_DIR.glob("*.py"):
        name = f.stem
        if not any(b["name"] == name for b in result):
            result.append({
                "name": name,
                "status": "idle",
                "pid": None,
                "script": str(f),
                "log_lines": 0,
            })
    return result

# ─────────────────────────────────────────────────────────────────
# SECTION 8: THERMAL WATCHDOG
# ─────────────────────────────────────────────────────────────────
_thermal_watchdog_active = True
_suspended_bots: List[str] = []

def thermal_watchdog():
    """Background thread: suspend bots if CPU temp > TEMP_CRITICAL."""
    global _suspended_bots
    while _thermal_watchdog_active:
        try:
            temp = get_cpu_temp()
            if temp >= TEMP_CRITICAL:
                with BOT_LOCK:
                    running = [n for n, p in BOT_PROCESSES.items() if p.poll() is None]
                if running:
                    log.warning(f"🌡 CRITICAL TEMP {temp}°C – suspending bots: {running}")
                    for name in running:
                        bot_stop(name)
                        if name not in _suspended_bots:
                            _suspended_bots.append(name)
                    if name in LOG_RING:
                        LOG_RING[name].append(
                            f"[{datetime.now().strftime('%H:%M:%S')}] "
                            f"⚠ AUTO-SUSPENDED: CPU temp {temp}°C > {TEMP_CRITICAL}°C"
                        )
            elif temp < TEMP_WARNING and _suspended_bots:
                log.info(f"🌡 Temp normal ({temp}°C). You can restart suspended bots.")
                _suspended_bots.clear()
        except Exception as e:
            log.error(f"Thermal watchdog error: {e}")
        time.sleep(10)

# ─────────────────────────────────────────────────────────────────
# SECTION 9: HTML DASHBOARD (embedded, dark terminal aesthetic)
# ─────────────────────────────────────────────────────────────────
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Pi Bot Server</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;700&family=Cairo:wght@300;400;600;700&display=swap" rel="stylesheet">
<style>
:root {
  --bg:       #0a0c10;
  --bg2:      #0f1218;
  --bg3:      #161b24;
  --border:   #1e2736;
  --accent:   #00d4aa;
  --accent2:  #0088ff;
  --accent3:  #ff6b35;
  --warn:     #ffb800;
  --danger:   #ff3b5c;
  --text:     #c9d1d9;
  --text2:    #6e7b8b;
  --green:    #39d353;
  --mono:     'JetBrains Mono', monospace;
  --sans:     'Cairo', sans-serif;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
html { font-size: 14px; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

/* ── Header ── */
.header {
  background: var(--bg2);
  border-bottom: 1px solid var(--border);
  padding: 0 1.5rem;
  height: 56px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  position: sticky;
  top: 0;
  z-index: 100;
}
.logo {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  font-family: var(--mono);
  font-size: 1rem;
  font-weight: 700;
  color: var(--accent);
  letter-spacing: 0.05em;
}
.logo span { color: var(--text2); font-weight: 300; font-size: 0.75rem; }
.header-meta {
  display: flex;
  align-items: center;
  gap: 1.5rem;
  font-family: var(--mono);
  font-size: 0.72rem;
  color: var(--text2);
}
.live-dot {
  width: 8px; height: 8px;
  background: var(--green);
  border-radius: 50%;
  display: inline-block;
  animation: pulse 1.5s infinite;
}
@keyframes pulse {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(57,211,83,.4); }
  50%       { opacity: .8; box-shadow: 0 0 0 5px rgba(57,211,83,0); }
}

/* ── Layout ── */
.layout {
  display: grid;
  grid-template-columns: 220px 1fr;
  flex: 1;
}
.sidebar {
  background: var(--bg2);
  border-left: 1px solid var(--border);
  padding: 1rem 0;
  position: sticky;
  top: 56px;
  height: calc(100vh - 56px);
  overflow-y: auto;
}
.nav-section { padding: 0.5rem 1rem 0.25rem; font-size: 0.65rem; color: var(--text2); letter-spacing: .1em; text-transform: uppercase; }
.nav-item {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.55rem 1.25rem;
  cursor: pointer;
  color: var(--text2);
  font-size: 0.85rem;
  transition: all .15s;
  border-right: 2px solid transparent;
  position: relative;
}
.nav-item:hover { background: var(--bg3); color: var(--text); }
.nav-item.active { color: var(--accent); border-right-color: var(--accent); background: rgba(0,212,170,.05); }
.nav-item .icon { font-size: 1rem; width: 20px; text-align: center; }

.main { padding: 1.5rem; overflow-y: auto; }

/* ── Tab Panels ── */
.tab-panel { display: none; animation: fadeIn .2s ease; }
.tab-panel.active { display: block; }
@keyframes fadeIn { from { opacity:0; transform:translateY(4px); } to { opacity:1; transform:translateY(0); } }

/* ── Cards ── */
.card {
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 1.25rem;
  margin-bottom: 1rem;
}
.card-title {
  font-size: 0.75rem;
  color: var(--text2);
  text-transform: uppercase;
  letter-spacing: .08em;
  margin-bottom: 1rem;
  display: flex;
  align-items: center;
  gap: .4rem;
}

/* ── Stats Grid ── */
.stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 1rem; margin-bottom: 1rem; }
.stat-card {
  background: var(--bg3);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 1.1rem;
  position: relative;
  overflow: hidden;
}
.stat-card::before {
  content: '';
  position: absolute;
  top: 0; left: 0; right: 0;
  height: 2px;
  background: var(--accent-color, var(--accent));
}
.stat-label { font-size: 0.7rem; color: var(--text2); margin-bottom: .4rem; font-family: var(--mono); }
.stat-value { font-size: 1.6rem; font-weight: 700; font-family: var(--mono); line-height: 1; }
.stat-sub { font-size: 0.7rem; color: var(--text2); margin-top: .25rem; }

/* ── Progress Bar ── */
.progress-wrap { margin-top: .5rem; }
.progress-bar {
  height: 4px;
  background: var(--bg);
  border-radius: 2px;
  overflow: hidden;
}
.progress-fill {
  height: 100%;
  border-radius: 2px;
  transition: width .5s ease;
  background: var(--accent);
}

/* ── Gauge ── */
.gauge-container { display: flex; justify-content: center; margin: .5rem 0; }
.gauge-svg text { font-family: var(--mono); }

/* ── Core usage bars ── */
.core-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: .4rem; margin-top: .5rem; }
.core-bar { display: flex; align-items: center; gap: .4rem; font-family: var(--mono); font-size: .7rem; color: var(--text2); }
.core-bar-inner { flex: 1; height: 6px; background: var(--bg); border-radius: 3px; overflow: hidden; }
.core-bar-fill { height: 100%; border-radius: 3px; background: linear-gradient(90deg, var(--accent2), var(--accent)); transition: width .5s; }

/* ── Buttons ── */
.btn {
  display: inline-flex;
  align-items: center;
  gap: .35rem;
  padding: .4rem .9rem;
  border: none;
  border-radius: 5px;
  cursor: pointer;
  font-size: .78rem;
  font-family: var(--sans);
  font-weight: 600;
  transition: all .15s;
  text-decoration: none;
}
.btn-primary { background: var(--accent); color: #000; }
.btn-primary:hover { filter: brightness(1.1); }
.btn-danger  { background: rgba(255,59,92,.15); color: var(--danger); border: 1px solid rgba(255,59,92,.3); }
.btn-danger:hover { background: rgba(255,59,92,.25); }
.btn-warn    { background: rgba(255,184,0,.12); color: var(--warn); border: 1px solid rgba(255,184,0,.3); }
.btn-warn:hover { background: rgba(255,184,0,.22); }
.btn-ghost   { background: var(--bg3); color: var(--text); border: 1px solid var(--border); }
.btn-ghost:hover { border-color: var(--accent); color: var(--accent); }
.btn-sm { padding: .25rem .6rem; font-size: .72rem; }

/* ── Bot Table ── */
.bot-table { width: 100%; border-collapse: collapse; font-size: .82rem; }
.bot-table th { text-align: right; padding: .6rem .8rem; color: var(--text2); font-size: .68rem; text-transform: uppercase; letter-spacing: .06em; border-bottom: 1px solid var(--border); font-weight: 400; }
.bot-table td { padding: .65rem .8rem; border-bottom: 1px solid var(--border); vertical-align: middle; }
.bot-table tr:last-child td { border-bottom: none; }
.bot-table tr:hover td { background: rgba(255,255,255,.02); }
.status-badge {
  display: inline-flex;
  align-items: center;
  gap: .3rem;
  padding: .2rem .55rem;
  border-radius: 20px;
  font-size: .68rem;
  font-family: var(--mono);
  font-weight: 600;
}
.status-running { background: rgba(57,211,83,.1); color: var(--green); }
.status-stopped { background: rgba(255,59,92,.1); color: var(--danger); }
.status-idle    { background: rgba(110,123,139,.1); color: var(--text2); }
.bot-actions { display: flex; gap: .4rem; justify-content: flex-end; }

/* ── Terminal / Code Editor ── */
.code-area {
  width: 100%;
  min-height: 280px;
  background: #070a0e;
  border: 1px solid var(--border);
  border-radius: 6px;
  color: #a8d8a8;
  font-family: var(--mono);
  font-size: .82rem;
  line-height: 1.6;
  padding: 1rem;
  resize: vertical;
  outline: none;
  transition: border-color .2s;
  tab-size: 4;
}
.code-area:focus { border-color: var(--accent); }

.log-terminal {
  background: #070a0e;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-family: var(--mono);
  font-size: .75rem;
  line-height: 1.6;
  padding: .75rem 1rem;
  height: 300px;
  overflow-y: auto;
  color: #7ec8a4;
  white-space: pre-wrap;
  word-break: break-all;
}
.log-terminal::-webkit-scrollbar { width: 4px; }
.log-terminal::-webkit-scrollbar-thumb { background: var(--border); border-radius: 2px; }
.log-terminal .log-ts { color: var(--text2); }
.log-terminal .log-warn { color: var(--warn); }
.log-terminal .log-err  { color: var(--danger); }

/* ── Form Elements ── */
.form-row { display: flex; gap: .75rem; align-items: flex-end; flex-wrap: wrap; margin-bottom: .75rem; }
.form-group { display: flex; flex-direction: column; gap: .35rem; flex: 1; min-width: 140px; }
.form-label { font-size: .72rem; color: var(--text2); }
.form-input {
  background: var(--bg3);
  border: 1px solid var(--border);
  border-radius: 5px;
  color: var(--text);
  padding: .45rem .75rem;
  font-size: .82rem;
  font-family: var(--sans);
  outline: none;
  transition: border-color .2s;
}
.form-input:focus { border-color: var(--accent); }

/* ── Alert Banner ── */
.alert {
  display: flex;
  align-items: center;
  gap: .6rem;
  padding: .65rem 1rem;
  border-radius: 6px;
  font-size: .82rem;
  margin-bottom: .75rem;
}
.alert-danger { background: rgba(255,59,92,.1); border: 1px solid rgba(255,59,92,.25); color: var(--danger); }
.alert-warn   { background: rgba(255,184,0,.1); border: 1px solid rgba(255,184,0,.25); color: var(--warn); }
.alert-ok     { background: rgba(0,212,170,.08); border: 1px solid rgba(0,212,170,.2); color: var(--accent); }
.alert-hidden { display: none; }

/* ── Upload Zone ── */
.upload-zone {
  border: 2px dashed var(--border);
  border-radius: 8px;
  padding: 2rem;
  text-align: center;
  cursor: pointer;
  transition: all .2s;
  color: var(--text2);
  font-size: .85rem;
}
.upload-zone:hover, .upload-zone.drag-over { border-color: var(--accent); color: var(--accent); background: rgba(0,212,170,.03); }
.upload-zone input { display: none; }

/* ── Toast ── */
.toast-container { position: fixed; bottom: 1.5rem; right: 1.5rem; display: flex; flex-direction: column; gap: .5rem; z-index: 9999; }
.toast {
  background: var(--bg3);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: .65rem 1rem;
  font-size: .82rem;
  display: flex;
  align-items: center;
  gap: .6rem;
  animation: slideIn .25s ease;
  min-width: 220px;
}
@keyframes slideIn { from { opacity:0; transform:translateX(20px); } to { opacity:1; transform:translateX(0); } }
.toast-ok   { border-color: rgba(0,212,170,.3); }
.toast-err  { border-color: rgba(255,59,92,.3); }
.toast-warn { border-color: rgba(255,184,0,.3); }

/* ── Scrollbars ── */
::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }
::-webkit-scrollbar-thumb:hover { background: #2e3d55; }

/* ── Responsive ── */
@media (max-width: 700px) {
  .layout { grid-template-columns: 1fr; }
  .sidebar { position: static; height: auto; display: flex; flex-wrap: wrap; border-left: none; border-bottom: 1px solid var(--border); }
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
}
</style>
</head>
<body>

<!-- ╔══ HEADER ══╗ -->
<header class="header">
  <div class="logo">
    <span>🍓</span>
    Pi Bot Server
    <span>v{{ version }}</span>
  </div>
  <div class="header-meta">
    <span><span class="live-dot"></span> LIVE</span>
    <span id="hdr-temp">--°C</span>
    <span id="hdr-cpu">CPU: --%</span>
    <span id="hdr-mem">RAM: --%</span>
    <span id="hdr-time"></span>
  </div>
</header>

<!-- ╔══ LAYOUT ══╗ -->
<div class="layout">

  <!-- Sidebar -->
  <nav class="sidebar">
    <div class="nav-section">لوحة التحكم</div>
    <div class="nav-item active" onclick="showTab('monitor')">
      <span class="icon">📊</span> مراقبة الأداء
    </div>
    <div class="nav-item" onclick="showTab('bots')">
      <span class="icon">🤖</span> إدارة البوتات
    </div>
    <div class="nav-item" onclick="showTab('editor')">
      <span class="icon">📝</span> محرر السكربتات
    </div>
    <div class="nav-item" onclick="showTab('logs')">
      <span class="icon">📋</span> السجلات
    </div>
    <div class="nav-section">النظام</div>
    <div class="nav-item" onclick="showTab('packages')">
      <span class="icon">📦</span> مدير المكتبات
    </div>
    <div class="nav-item" onclick="showTab('system')">
      <span class="icon">⚙️</span> معلومات النظام
    </div>
  </nav>

  <!-- Main Content -->
  <main class="main">

    <!-- ── ALERT BANNER ── -->
    <div id="main-alert" class="alert alert-hidden"></div>

    <!-- ════════════════════════════════════
         TAB 1: PERFORMANCE MONITOR
    ════════════════════════════════════ -->
    <div id="tab-monitor" class="tab-panel active">

      <div class="stats-grid">
        <!-- CPU -->
        <div class="stat-card" style="--accent-color: var(--accent2)">
          <div class="stat-label">🖥 CPU Usage</div>
          <div class="stat-value" id="m-cpu">--%</div>
          <div class="stat-sub" id="m-cpu-freq">-- MHz</div>
          <div class="progress-wrap">
            <div class="progress-bar"><div class="progress-fill" id="pb-cpu" style="width:0%;background:var(--accent2)"></div></div>
          </div>
        </div>
        <!-- Temperature -->
        <div class="stat-card" style="--accent-color: var(--accent3)">
          <div class="stat-label">🌡 Temperature</div>
          <div class="stat-value" id="m-temp">--°C</div>
          <div class="stat-sub" id="m-temp-status">Checking...</div>
          <div class="progress-wrap">
            <div class="progress-bar"><div class="progress-fill" id="pb-temp" style="width:0%;background:var(--accent3)"></div></div>
          </div>
        </div>
        <!-- RAM -->
        <div class="stat-card" style="--accent-color: var(--accent)">
          <div class="stat-label">💾 Memory (RAM)</div>
          <div class="stat-value" id="m-mem">--%</div>
          <div class="stat-sub" id="m-mem-detail">-- / -- MB</div>
          <div class="progress-wrap">
            <div class="progress-bar"><div class="progress-fill" id="pb-mem" style="width:0%"></div></div>
          </div>
        </div>
        <!-- SWAP -->
        <div class="stat-card" style="--accent-color: #9b59b6">
          <div class="stat-label">🔄 SWAP (ZRAM)</div>
          <div class="stat-value" id="m-swap">--%</div>
          <div class="stat-sub" id="m-swap-detail">-- / -- MB</div>
          <div class="progress-wrap">
            <div class="progress-bar"><div class="progress-fill" id="pb-swap" style="width:0%;background:#9b59b6"></div></div>
          </div>
        </div>
        <!-- Disk -->
        <div class="stat-card" style="--accent-color: var(--warn)">
          <div class="stat-label">💿 Disk Usage</div>
          <div class="stat-value" id="m-disk">--%</div>
          <div class="stat-sub" id="m-disk-detail">-- / -- GB</div>
          <div class="progress-wrap">
            <div class="progress-bar"><div class="progress-fill" id="pb-disk" style="width:0%;background:var(--warn)"></div></div>
          </div>
        </div>
        <!-- Uptime -->
        <div class="stat-card" style="--accent-color: var(--green)">
          <div class="stat-label">⏱ Uptime</div>
          <div class="stat-value" id="m-uptime" style="font-size:1.2rem">-- hr</div>
          <div class="stat-sub" id="m-load">Load: --</div>
        </div>
      </div>

      <!-- Per-core CPU -->
      <div class="card">
        <div class="card-title">🖥 Per-Core CPU Usage</div>
        <div id="core-grid" class="core-grid"></div>
      </div>

      <!-- Network -->
      <div class="card">
        <div class="card-title">🌐 Network I/O</div>
        <div style="display:flex;gap:2rem;font-family:var(--mono);font-size:.85rem;">
          <div>⬆ Sent: <strong id="net-sent" style="color:var(--accent)">--</strong> MB</div>
          <div>⬇ Recv: <strong id="net-recv" style="color:var(--accent2)">--</strong> MB</div>
        </div>
      </div>
    </div>

    <!-- ════════════════════════════════════
         TAB 2: BOT CONTROLLER
    ════════════════════════════════════ -->
    <div id="tab-bots" class="tab-panel">
      <div class="card">
        <div class="card-title" style="justify-content:space-between;">
          <span>🤖 Bot Controller</span>
          <button class="btn btn-ghost btn-sm" onclick="loadBots()">🔄 تحديث</button>
        </div>

        <!-- Quick Start Form -->
        <div class="form-row" style="margin-bottom:1rem;">
          <div class="form-group">
            <label class="form-label">اسم البوت</label>
            <input class="form-input" id="new-bot-name" placeholder="my_bot" style="direction:ltr;">
          </div>
          <div class="form-group" style="flex:2;">
            <label class="form-label">مسار السكربت</label>
            <input class="form-input" id="new-bot-path" placeholder="/home/pi/.pi_bot_server/bots/my_bot.py" style="direction:ltr;">
          </div>
          <div>
            <button class="btn btn-primary" onclick="startNewBot()">▶ تشغيل</button>
          </div>
        </div>

        <!-- Bot Table -->
        <table class="bot-table">
          <thead>
            <tr>
              <th>الاسم</th>
              <th>الحالة</th>
              <th>PID</th>
              <th>السكربت</th>
              <th>الإجراءات</th>
            </tr>
          </thead>
          <tbody id="bot-tbody">
            <tr><td colspan="5" style="text-align:center;color:var(--text2);padding:2rem;">جارٍ التحميل...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ════════════════════════════════════
         TAB 3: SCRIPT EDITOR
    ════════════════════════════════════ -->
    <div id="tab-editor" class="tab-panel">
      <div class="card">
        <div class="card-title">📝 محرر السكربتات</div>
        <div class="form-row">
          <div class="form-group">
            <label class="form-label">اسم الملف</label>
            <input class="form-input" id="ed-filename" value="my_bot.py" style="direction:ltr;">
          </div>
          <div>
            <button class="btn btn-primary" onclick="saveScript()">💾 حفظ</button>
          </div>
          <div>
            <button class="btn btn-ghost" onclick="loadScript()">📂 تحميل</button>
          </div>
          <div>
            <button class="btn btn-warn" onclick="clearEditor()">🗑 مسح</button>
          </div>
        </div>
        <textarea class="code-area" id="code-editor" spellcheck="false" placeholder="# اكتب سكربت Python هنا...
# مثال:
import time
print('Hello from Pi Bot Server!')
while True:
    print('Bot is running...')
    time.sleep(5)
" onkeydown="handleTab(event)"></textarea>
      </div>

      <!-- File Upload -->
      <div class="card">
        <div class="card-title">📤 رفع ملف سكربت</div>
        <div class="upload-zone" id="upload-zone" onclick="document.getElementById('file-input').click()"
             ondragover="event.preventDefault();this.classList.add('drag-over')"
             ondragleave="this.classList.remove('drag-over')"
             ondrop="handleFileDrop(event)">
          <input type="file" id="file-input" accept=".py,.txt" onchange="handleFileSelect(event)">
          <div style="font-size:2rem;margin-bottom:.5rem;">📁</div>
          <div>اسحب وأفلت ملف Python هنا، أو انقر للاختيار</div>
          <div style="font-size:.72rem;margin-top:.3rem;color:var(--text2)">الملفات المدعومة: .py, .txt</div>
        </div>
      </div>

      <!-- Saved Scripts -->
      <div class="card">
        <div class="card-title">📂 السكربتات المحفوظة</div>
        <div id="saved-scripts-list" style="color:var(--text2);font-size:.82rem;">
          جارٍ التحميل...
        </div>
      </div>
    </div>

    <!-- ════════════════════════════════════
         TAB 4: LOGS VIEWER
    ════════════════════════════════════ -->
    <div id="tab-logs" class="tab-panel">
      <div class="card">
        <div class="card-title" style="justify-content:space-between;">
          <span>📋 سجلات البوتات</span>
          <div style="display:flex;gap:.5rem;align-items:center;">
            <select class="form-input" id="log-bot-select" style="min-width:140px;" onchange="loadLogs()">
              <option value="">-- اختر بوت --</option>
            </select>
            <button class="btn btn-ghost btn-sm" onclick="loadLogs()">🔄</button>
            <button class="btn btn-ghost btn-sm" onclick="clearLogs()">🗑</button>
          </div>
        </div>
        <div class="log-terminal" id="log-output">اختر بوتاً لعرض سجلاته...</div>
        <div style="margin-top:.5rem;display:flex;gap:.5rem;align-items:center;">
          <label style="display:flex;align-items:center;gap:.4rem;font-size:.78rem;color:var(--text2);cursor:pointer;">
            <input type="checkbox" id="auto-refresh-logs" checked onchange="toggleLogRefresh()">
            تحديث تلقائي
          </label>
        </div>
      </div>
    </div>

    <!-- ════════════════════════════════════
         TAB 5: PACKAGE MANAGER
    ════════════════════════════════════ -->
    <div id="tab-packages" class="tab-panel">

      <!-- Install Card -->
      <div class="card">
        <div class="card-title">📦 تثبيت مكتبة Python</div>
        <div class="form-row" style="align-items:flex-end;">
          <div class="form-group" style="flex:2;">
            <label class="form-label">اسم المكتبة (أو عدة مكتبات مفصولة بمسافة)</label>
            <input class="form-input" id="pkg-input"
                   placeholder="مثال: requests   أو   telethon python-dotenv"
                   style="direction:ltr;font-family:var(--mono);"
                   onkeydown="if(event.key==='Enter') installPackage()">
          </div>
          <div class="form-group" style="min-width:140px;">
            <label class="form-label">إصدار محدد (اختياري)</label>
            <input class="form-input" id="pkg-version"
                   placeholder="مثال: ==2.1.0"
                   style="direction:ltr;font-family:var(--mono);">
          </div>
          <div style="display:flex;gap:.5rem;">
            <button class="btn btn-primary" id="install-btn" onclick="installPackage()">
              ⬇ تثبيت
            </button>
            <button class="btn btn-ghost" onclick="upgradePackage()">
              ⬆ تحديث
            </button>
          </div>
        </div>

        <!-- Quick Install Buttons -->
        <div style="margin-top:.75rem;">
          <div class="form-label" style="margin-bottom:.5rem;">⚡ تثبيت سريع للمكتبات الشائعة:</div>
          <div style="display:flex;flex-wrap:wrap;gap:.4rem;">
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('telethon')">📱 telethon</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('python-telegram-bot')">🤖 python-telegram-bot</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('requests')">🌐 requests</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('aiohttp')">⚡ aiohttp</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('python-dotenv')">🔑 python-dotenv</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('schedule')">⏱ schedule</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('httpx')">🔗 httpx</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('pydantic')">✅ pydantic</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('paramiko')">🔐 paramiko</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('pillow')">🖼 pillow</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('pandas')">📊 pandas</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('openai')">🧠 openai</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('anthropic')">🤖 anthropic</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('discord.py')">💬 discord.py</button>
            <button class="btn btn-ghost btn-sm" onclick="quickInstall('selenium')">🌍 selenium</button>
          </div>
        </div>
      </div>

      <!-- Terminal Output -->
      <div class="card">
        <div class="card-title" style="justify-content:space-between;">
          <span>🖥 مخرجات التثبيت</span>
          <div style="display:flex;gap:.5rem;">
            <span id="pkg-status-badge" style="display:none;"></span>
            <button class="btn btn-ghost btn-sm" onclick="clearPkgTerminal()">🗑 مسح</button>
          </div>
        </div>
        <div class="log-terminal" id="pkg-terminal" style="height:220px;">
جاهز لتثبيت المكتبات...
        </div>
      </div>

      <!-- Installed Packages -->
      <div class="card">
        <div class="card-title" style="justify-content:space-between;">
          <span>📋 المكتبات المثبتة</span>
          <div style="display:flex;gap:.5rem;align-items:center;">
            <input class="form-input" id="pkg-search" placeholder="بحث..." style="width:140px;direction:ltr;"
                   oninput="filterPackages()">
            <button class="btn btn-ghost btn-sm" onclick="loadInstalledPackages()">🔄</button>
          </div>
        </div>
        <div id="pkg-list-wrap" style="max-height:280px;overflow-y:auto;">
          <div style="color:var(--text2);font-size:.82rem;text-align:center;padding:1.5rem;">
            اضغط 🔄 لتحميل قائمة المكتبات
          </div>
        </div>
      </div>

    </div>

    <!-- ════════════════════════════════════
         TAB 6: SYSTEM INFO
    ════════════════════════════════════ -->
    <div id="tab-system" class="tab-panel">
      <div class="card">
        <div class="card-title">⚙️ معلومات النظام</div>
        <div id="sys-info" style="font-family:var(--mono);font-size:.8rem;line-height:2;color:var(--text2);">
          جارٍ التحميل...
        </div>
      </div>
      <div class="card">
        <div class="card-title">🌡 إعدادات الحرارة</div>
        <div style="display:flex;gap:2rem;font-size:.85rem;">
          <div>درجة التحذير: <strong style="color:var(--warn)">{{ temp_warning }}°C</strong></div>
          <div>درجة الإيقاف: <strong style="color:var(--danger)">{{ temp_critical }}°C</strong></div>
        </div>
        <div id="suspended-bots" style="margin-top:.75rem;font-size:.8rem;color:var(--text2);">
          لا توجد بوتات موقوفة بسبب الحرارة.
        </div>
      </div>
    </div>

  </main>
</div>

<!-- Toast Container -->
<div class="toast-container" id="toasts"></div>

<script>
// ─── State ───────────────────────────────────────────────────────
let statsInterval = null;
let botsInterval = null;
let logsInterval = null;
let autoRefreshLogs = true;

// ─── Navigation ──────────────────────────────────────────────────
function showTab(name) {
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  event.currentTarget.classList.add('active');
  if (name === 'bots')     loadBots();
  if (name === 'logs')     { loadBotSelect(); loadLogs(); }
  if (name === 'editor')   loadSavedScripts();
  if (name === 'packages') loadInstalledPackages();
  if (name === 'system')   loadSysInfo();
}

// ─── Clock ───────────────────────────────────────────────────────
function updateClock() {
  const now = new Date();
  document.getElementById('hdr-time').textContent =
    now.toLocaleTimeString('ar-SA', {hour:'2-digit', minute:'2-digit', second:'2-digit'});
}
setInterval(updateClock, 1000);
updateClock();

// ─── Stats Polling ───────────────────────────────────────────────
async function fetchStats() {
  try {
    const r = await fetch('/api/stats');
    const d = await r.json();
    updateMonitor(d);
    updateHeader(d);
    checkAlerts(d);
  } catch(e) { console.error('Stats error:', e); }
}

function updateHeader(d) {
  const t = d.temperature.celsius;
  document.getElementById('hdr-temp').textContent = t + '°C';
  document.getElementById('hdr-temp').style.color =
    t >= {{ temp_critical }} ? 'var(--danger)' : t >= {{ temp_warning }} ? 'var(--warn)' : 'var(--green)';
  document.getElementById('hdr-cpu').textContent = 'CPU: ' + d.cpu.percent + '%';
  document.getElementById('hdr-mem').textContent = 'RAM: ' + d.memory.percent + '%';
}

function updateMonitor(d) {
  // CPU
  setVal('m-cpu', d.cpu.percent + '%');
  setVal('m-cpu-freq', d.cpu.freq_mhz + ' MHz');
  setBar('pb-cpu', d.cpu.percent);

  // Temp
  const t = d.temperature.celsius;
  setVal('m-temp', t + '°C');
  const tEl = document.getElementById('m-temp');
  tEl.style.color = t >= {{ temp_critical }} ? 'var(--danger)' : t >= {{ temp_warning }} ? 'var(--warn)' : 'var(--green)';
  setVal('m-temp-status', d.temperature.status === 'ok' ? '✅ طبيعي' : d.temperature.status === 'warning' ? '⚠ تحذير' : '🔴 حرج!');
  const pct = Math.min((t / 100) * 100, 100);
  const bar = document.getElementById('pb-temp');
  bar.style.width = pct + '%';
  bar.style.background = t >= {{ temp_critical }} ? 'var(--danger)' : t >= {{ temp_warning }} ? 'var(--warn)' : 'var(--accent3)';

  // RAM
  setVal('m-mem', d.memory.percent + '%');
  setVal('m-mem-detail', d.memory.used_mb + ' / ' + d.memory.total_mb + ' MB');
  setBar('pb-mem', d.memory.percent);

  // Swap
  setVal('m-swap', d.swap.percent + '%');
  setVal('m-swap-detail', d.swap.used_mb + ' / ' + d.swap.total_mb + ' MB');
  setBar('pb-swap', d.swap.percent);

  // Disk
  setVal('m-disk', d.disk.percent + '%');
  setVal('m-disk-detail', d.disk.used_gb + ' / ' + d.disk.total_gb + ' GB');
  setBar('pb-disk', d.disk.percent);

  // Uptime
  setVal('m-uptime', d.uptime_hours + ' hr');
  setVal('m-load', 'Load: ' + d.load_avg.map(x => x.toFixed(2)).join(' '));

  // Per-core
  const cg = document.getElementById('core-grid');
  cg.innerHTML = d.cpu.per_core.map((pct, i) =>
    `<div class="core-bar">
       <span style="min-width:42px">Core ${i}</span>
       <div class="core-bar-inner"><div class="core-bar-fill" style="width:${pct}%"></div></div>
       <span style="min-width:36px;text-align:left">${pct}%</span>
     </div>`
  ).join('');

  // Network
  setVal('net-sent', d.network.bytes_sent_mb);
  setVal('net-recv', d.network.bytes_recv_mb);
}

function setVal(id, v) {
  const el = document.getElementById(id);
  if (el) el.textContent = v;
}
function setBar(id, pct) {
  const el = document.getElementById(id);
  if (el) el.style.width = Math.min(pct, 100) + '%';
}

function checkAlerts(d) {
  const alertEl = document.getElementById('main-alert');
  const t = d.temperature.celsius;
  if (t >= {{ temp_critical }}) {
    alertEl.className = 'alert alert-danger';
    alertEl.innerHTML = `🔴 <strong>تحذير حرج!</strong> درجة حرارة المعالج ${t}°C تتجاوز الحد المسموح ({{ temp_critical }}°C). تم إيقاف البوتات تلقائياً.`;
  } else if (t >= {{ temp_warning }}) {
    alertEl.className = 'alert alert-warn';
    alertEl.innerHTML = `⚠ <strong>تحذير:</strong> درجة الحرارة ${t}°C مرتفعة. تأكد من التهوية الكافية.`;
  } else {
    alertEl.className = 'alert alert-hidden';
  }
}

// ─── Bot Controller ──────────────────────────────────────────────
async function loadBots() {
  try {
    const r = await fetch('/api/bots');
    const bots = await r.json();
    renderBots(bots);
    // Also update log select
    const sel = document.getElementById('log-bot-select');
    if (sel) {
      const cur = sel.value;
      sel.innerHTML = '<option value="">-- اختر بوت --</option>' +
        bots.map(b => `<option value="${b.name}" ${b.name===cur?'selected':''}>${b.name}</option>`).join('');
    }
  } catch(e) { console.error('bots error:', e); }
}

function renderBots(bots) {
  const tbody = document.getElementById('bot-tbody');
  if (!bots.length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text2);padding:2rem;">لا توجد بوتات. أضف بوتاً أعلاه.</td></tr>';
    return;
  }
  tbody.innerHTML = bots.map(b => `
    <tr>
      <td style="font-family:var(--mono);font-weight:600;">${b.name}</td>
      <td><span class="status-badge status-${b.status}">
        ${b.status==='running'?'●':'○'} ${b.status==='running'?'يعمل':b.status==='stopped'?'متوقف':'خامل'}
      </span></td>
      <td style="font-family:var(--mono);color:var(--text2)">${b.pid || '--'}</td>
      <td style="font-family:var(--mono);font-size:.7rem;color:var(--text2);max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${b.script}">${b.script}</td>
      <td>
        <div class="bot-actions">
          ${b.status!=='running'
            ? `<button class="btn btn-primary btn-sm" onclick="botAction('start','${b.name}','${b.script}')">▶</button>`
            : `<button class="btn btn-warn btn-sm" onclick="botAction('restart','${b.name}')">↺</button>
               <button class="btn btn-danger btn-sm" onclick="botAction('stop','${b.name}')">⏹</button>`}
          <button class="btn btn-ghost btn-sm" onclick="viewBotLogs('${b.name}')">📋</button>
        </div>
      </td>
    </tr>
  `).join('');
}

async function startNewBot() {
  const name = document.getElementById('new-bot-name').value.trim();
  const path = document.getElementById('new-bot-path').value.trim();
  if (!name || !path) { toast('أدخل اسم البوت ومسار السكربت', 'warn'); return; }
  await botAction('start', name, path);
}

async function botAction(action, name, scriptPath='') {
  try {
    const payload = { name, action };
    if (scriptPath) payload.script = scriptPath;
    const r = await fetch('/api/bots/control', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify(payload)
    });
    const d = await r.json();
    toast(d.message, d.success ? 'ok' : 'err');
    setTimeout(loadBots, 500);
  } catch(e) { toast('خطأ في الاتصال', 'err'); }
}

function viewBotLogs(name) {
  showTab('logs');
  // Manually select in nav
  document.querySelectorAll('.nav-item').forEach((n,i) => {
    if (i===3) n.classList.add('active'); else n.classList.remove('active');
  });
  setTimeout(() => {
    document.getElementById('log-bot-select').value = name;
    loadLogs();
  }, 100);
}

// ─── Editor ──────────────────────────────────────────────────────
function handleTab(e) {
  if (e.key === 'Tab') {
    e.preventDefault();
    const ta = e.target;
    const s = ta.selectionStart, en = ta.selectionEnd;
    ta.value = ta.value.substring(0,s) + '    ' + ta.value.substring(en);
    ta.selectionStart = ta.selectionEnd = s + 4;
  }
}

async function saveScript() {
  const filename = document.getElementById('ed-filename').value.trim();
  const code = document.getElementById('code-editor').value;
  if (!filename) { toast('أدخل اسم الملف', 'warn'); return; }
  try {
    const r = await fetch('/api/scripts/save', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ filename, code })
    });
    const d = await r.json();
    toast(d.message, d.success ? 'ok' : 'err');
    loadSavedScripts();
  } catch(e) { toast('فشل الحفظ', 'err'); }
}

async function loadScript() {
  const filename = document.getElementById('ed-filename').value.trim();
  if (!filename) { toast('أدخل اسم الملف للتحميل', 'warn'); return; }
  try {
    const r = await fetch('/api/scripts/load?filename=' + encodeURIComponent(filename));
    const d = await r.json();
    if (d.success) {
      document.getElementById('code-editor').value = d.code;
      toast('تم تحميل الملف', 'ok');
    } else {
      toast(d.message, 'err');
    }
  } catch(e) { toast('فشل التحميل', 'err'); }
}

function clearEditor() {
  document.getElementById('code-editor').value = '';
  toast('تم مسح المحرر', 'ok');
}

async function loadSavedScripts() {
  try {
    const r = await fetch('/api/scripts/list');
    const d = await r.json();
    const container = document.getElementById('saved-scripts-list');
    if (!d.scripts.length) {
      container.innerHTML = '<span style="color:var(--text2)">لا توجد سكربتات محفوظة بعد.</span>';
      return;
    }
    container.innerHTML = d.scripts.map(s =>
      `<div style="display:flex;align-items:center;gap:.6rem;padding:.4rem 0;border-bottom:1px solid var(--border);">
         <span style="font-family:var(--mono);flex:1">${s}</span>
         <button class="btn btn-ghost btn-sm" onclick="openScript('${s}')">📂 فتح</button>
         <button class="btn btn-primary btn-sm" onclick="quickStartScript('${s}')">▶ تشغيل</button>
       </div>`
    ).join('');
  } catch(e) {}
}

function openScript(filename) {
  document.getElementById('ed-filename').value = filename;
  loadScript();
}

function quickStartScript(filename) {
  const name = filename.replace('.py', '');
  document.getElementById('new-bot-name').value = name;
  document.getElementById('new-bot-path').value = `{{ bots_dir }}/${filename}`;
  showTab('bots');
  document.querySelectorAll('.nav-item')[1].classList.add('active');
  document.querySelectorAll('.nav-item')[2].classList.remove('active');
}

// File upload
function handleFileSelect(e) {
  const file = e.target.files[0];
  if (!file) return;
  readUploadedFile(file);
}
function handleFileDrop(e) {
  e.preventDefault();
  document.getElementById('upload-zone').classList.remove('drag-over');
  const file = e.dataTransfer.files[0];
  if (!file) return;
  readUploadedFile(file);
}
function readUploadedFile(file) {
  const reader = new FileReader();
  reader.onload = (e) => {
    document.getElementById('code-editor').value = e.target.result;
    document.getElementById('ed-filename').value = file.name;
    toast(`تم رفع: ${file.name}`, 'ok');
  };
  reader.readAsText(file);
}

// ─── Logs ────────────────────────────────────────────────────────
async function loadBotSelect() {
  await loadBots();
}

async function loadLogs() {
  const name = document.getElementById('log-bot-select').value;
  if (!name) return;
  try {
    const r = await fetch('/api/bots/logs?name=' + encodeURIComponent(name));
    const d = await r.json();
    const term = document.getElementById('log-output');
    if (d.logs && d.logs.length) {
      term.innerHTML = d.logs.map(line => {
        const cls = line.includes('ERROR') || line.includes('⚠') ? 'log-err' :
                    line.includes('WARN') ? 'log-warn' : '';
        return `<div class="${cls}">${escHtml(line)}</div>`;
      }).join('');
      term.scrollTop = term.scrollHeight;
    } else {
      term.innerHTML = '<span style="color:var(--text2)">لا توجد سجلات بعد...</span>';
    }
  } catch(e) {}
}

function clearLogs() {
  document.getElementById('log-output').innerHTML = '<span style="color:var(--text2)">تم مسح السجلات.</span>';
}

function toggleLogRefresh() {
  autoRefreshLogs = document.getElementById('auto-refresh-logs').checked;
}

// ─── System Info ─────────────────────────────────────────────────
async function loadSysInfo() {
  try {
    const r = await fetch('/api/sysinfo');
    const d = await r.json();
    document.getElementById('sys-info').innerHTML = Object.entries(d)
      .map(([k,v]) => `<div><span style="color:var(--accent);min-width:200px;display:inline-block">${k}</span> ${v}</div>`)
      .join('');
    const sb = document.getElementById('suspended-bots');
    if (d['Suspended Bots'] && d['Suspended Bots'] !== 'None') {
      sb.innerHTML = `⚠ بوتات موقوفة بسبب الحرارة: <strong style="color:var(--warn)">${d['Suspended Bots']}</strong>`;
    }
  } catch(e) {}
}

// ─── Toast ───────────────────────────────────────────────────────
function toast(msg, type='ok') {
  const icons = {ok:'✅', err:'❌', warn:'⚠️'};
  const tc = document.getElementById('toasts');
  const el = document.createElement('div');
  el.className = `toast toast-${type}`;
  el.innerHTML = `${icons[type]||'ℹ'} ${escHtml(msg)}`;
  tc.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

// ─── Package Manager ─────────────────────────────────────────────
let pkgInstalling = false;
let _allPackages = [];

function pkgLog(line, type='') {
  const term = document.getElementById('pkg-terminal');
  const ts = new Date().toLocaleTimeString('ar-SA',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
  const cls = type === 'err' ? 'log-err' : type === 'warn' ? 'log-warn' : type === 'ok' ? '' : '';
  const color = type === 'ok' ? 'color:var(--green)' : type === 'err' ? 'color:var(--danger)' : type === 'warn' ? 'color:var(--warn)' : '';
  term.innerHTML += `<div style="${color}">[${ts}] ${escHtml(line)}</div>`;
  term.scrollTop = term.scrollHeight;
}

function clearPkgTerminal() {
  document.getElementById('pkg-terminal').innerHTML = 'جاهز لتثبيت المكتبات...\n';
}

function setPkgStatus(status) {
  const badge = document.getElementById('pkg-status-badge');
  const btn = document.getElementById('install-btn');
  if (status === 'installing') {
    badge.style.display = 'inline-flex';
    badge.className = 'status-badge status-running';
    badge.innerHTML = '● جارٍ التثبيت...';
    btn.disabled = true;
    btn.textContent = '⏳ جارٍ...';
    pkgInstalling = true;
  } else if (status === 'done') {
    badge.style.display = 'inline-flex';
    badge.className = 'status-badge status-running';
    badge.style.background = 'rgba(57,211,83,.1)';
    badge.style.color = 'var(--green)';
    badge.innerHTML = '✅ اكتمل';
    btn.disabled = false;
    btn.textContent = '⬇ تثبيت';
    pkgInstalling = false;
    setTimeout(() => { badge.style.display = 'none'; }, 4000);
  } else if (status === 'error') {
    badge.style.display = 'inline-flex';
    badge.className = 'status-badge status-stopped';
    badge.innerHTML = '❌ فشل';
    btn.disabled = false;
    btn.textContent = '⬇ تثبيت';
    pkgInstalling = false;
  }
}

async function installPackage(upgrade=false) {
  if (pkgInstalling) return;
  let pkgName = document.getElementById('pkg-input').value.trim();
  const version = document.getElementById('pkg-version').value.trim();
  if (!pkgName) { toast('أدخل اسم المكتبة', 'warn'); return; }
  if (version && !pkgName.includes(' ')) pkgName = pkgName + version;

  clearPkgTerminal();
  setPkgStatus('installing');
  pkgLog(`${upgrade ? '⬆ تحديث' : '⬇ تثبيت'}: ${pkgName}`, 'warn');
  pkgLog('─'.repeat(50));

  try {
    const resp = await fetch('/api/packages/install', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ packages: pkgName, upgrade })
    });
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let success = false;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk = decoder.decode(value);
      const lines = chunk.split('\n');
      for (const line of lines) {
        if (!line.trim()) continue;
        try {
          const obj = JSON.parse(line);
          if (obj.type === 'stdout') pkgLog(obj.data);
          else if (obj.type === 'stderr') pkgLog(obj.data, 'warn');
          else if (obj.type === 'done') {
            success = obj.success;
            pkgLog('─'.repeat(50));
            pkgLog(obj.message, obj.success ? 'ok' : 'err');
          }
        } catch { pkgLog(line); }
      }
    }
    setPkgStatus(success ? 'done' : 'error');
    toast(success ? 'تم التثبيت بنجاح!' : 'فشل التثبيت', success ? 'ok' : 'err');
    if (success) loadInstalledPackages();
  } catch(e) {
    pkgLog('خطأ في الاتصال: ' + e.message, 'err');
    setPkgStatus('error');
    toast('خطأ في الاتصال', 'err');
  }
}

async function upgradePackage() {
  await installPackage(true);
}

function quickInstall(name) {
  document.getElementById('pkg-input').value = name;
  document.getElementById('pkg-version').value = '';
  installPackage();
}

async function uninstallPackage(name) {
  if (!confirm(`هل أنت متأكد من إزالة: ${name}؟`)) return;
  clearPkgTerminal();
  setPkgStatus('installing');
  pkgLog(`🗑 إزالة: ${name}`, 'warn');
  try {
    const r = await fetch('/api/packages/uninstall', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ package: name })
    });
    const d = await r.json();
    pkgLog(d.output || '', d.success ? 'ok' : 'err');
    pkgLog(d.message, d.success ? 'ok' : 'err');
    setPkgStatus(d.success ? 'done' : 'error');
    toast(d.message, d.success ? 'ok' : 'err');
    if (d.success) loadInstalledPackages();
  } catch(e) {
    setPkgStatus('error');
    toast('خطأ في الاتصال', 'err');
  }
}

async function loadInstalledPackages() {
  const wrap = document.getElementById('pkg-list-wrap');
  wrap.innerHTML = '<div style="text-align:center;padding:1rem;color:var(--text2);">⏳ جارٍ التحميل...</div>';
  try {
    const r = await fetch('/api/packages/list');
    const d = await r.json();
    _allPackages = d.packages || [];
    renderPackages(_allPackages);
  } catch(e) {
    wrap.innerHTML = '<div style="color:var(--danger);padding:1rem;">فشل تحميل القائمة</div>';
  }
}

function filterPackages() {
  const q = document.getElementById('pkg-search').value.toLowerCase();
  const filtered = q ? _allPackages.filter(p => p.name.toLowerCase().includes(q)) : _allPackages;
  renderPackages(filtered);
}

function renderPackages(pkgs) {
  const wrap = document.getElementById('pkg-list-wrap');
  if (!pkgs.length) {
    wrap.innerHTML = '<div style="color:var(--text2);padding:1rem;text-align:center;">لا توجد نتائج</div>';
    return;
  }
  wrap.innerHTML = `
    <table class="bot-table">
      <thead><tr>
        <th>المكتبة</th>
        <th>الإصدار</th>
        <th>الإجراء</th>
      </tr></thead>
      <tbody>
        ${pkgs.map(p => `
          <tr>
            <td style="font-family:var(--mono);font-weight:600;">${escHtml(p.name)}</td>
            <td style="font-family:var(--mono);color:var(--text2);">${escHtml(p.version)}</td>
            <td>
              <div class="bot-actions">
                <button class="btn btn-warn btn-sm" onclick="quickInstall('${escHtml(p.name)}');upgradePackage()">⬆</button>
                <button class="btn btn-danger btn-sm" onclick="uninstallPackage('${escHtml(p.name)}')">🗑</button>
              </div>
            </td>
          </tr>`).join('')}
      </tbody>
    </table>`;
}

// ─── Init & Intervals ────────────────────────────────────────────
fetchStats();
loadBots();
statsInterval = setInterval(fetchStats, 3000);
botsInterval  = setInterval(loadBots, 5000);
logsInterval  = setInterval(() => { if (autoRefreshLogs) loadLogs(); }, 2000);
</script>
</body>
</html>
"""

# ─────────────────────────────────────────────────────────────────
# SECTION 10: FLASK APPLICATION
# ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10MB upload limit

def _json_ok(data: dict) -> Any:
    return jsonify({"success": True, **data})

def _json_err(msg: str, code: int = 400) -> Any:
    return jsonify({"success": False, "message": msg}), code

# ── Routes ──────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template_string(
        DASHBOARD_HTML,
        version=VERSION,
        temp_warning=int(TEMP_WARNING),
        temp_critical=int(TEMP_CRITICAL),
        bots_dir=str(BOTS_DIR),
    )

@app.route("/api/stats")
def api_stats():
    try:
        return jsonify(get_system_stats())
    except Exception as e:
        log.error(f"Stats error: {e}")
        return _json_err(str(e), 500)

@app.route("/api/bots")
def api_bots():
    try:
        return jsonify(get_all_bots())
    except Exception as e:
        return _json_err(str(e), 500)

@app.route("/api/bots/control", methods=["POST"])
def api_bots_control():
    data = request.get_json(silent=True) or {}
    name   = data.get("name", "").strip()
    action = data.get("action", "").strip()
    script = data.get("script", "").strip()

    if not name or not action:
        return _json_err("name and action required")

    if action == "start":
        if not script:
            # Try default location
            script = str(BOTS_DIR / f"{name}.py")
        result = bot_start(name, script)
    elif action == "stop":
        result = bot_stop(name)
    elif action == "restart":
        result = bot_restart(name)
    else:
        return _json_err(f"Unknown action: {action}")

    return jsonify(result)

@app.route("/api/bots/logs")
def api_bots_logs():
    name = request.args.get("name", "").strip()
    if not name:
        return _json_err("name required")
    logs = list(LOG_RING.get(name, []))
    return jsonify({"name": name, "logs": logs})

@app.route("/api/scripts/save", methods=["POST"])
def api_scripts_save():
    data = request.get_json(silent=True) or {}
    filename = secure_filename(data.get("filename", ""))
    code = data.get("code", "")
    if not filename:
        return _json_err("filename required")
    if not filename.endswith(".py"):
        filename += ".py"
    target = BOTS_DIR / filename
    try:
        BOTS_DIR.mkdir(parents=True, exist_ok=True)
        target.write_text(code, encoding="utf-8")
        return jsonify({"success": True, "message": f"تم حفظ {filename}", "path": str(target)})
    except Exception as e:
        return _json_err(str(e), 500)

@app.route("/api/scripts/load")
def api_scripts_load():
    filename = secure_filename(request.args.get("filename", ""))
    if not filename:
        return _json_err("filename required")
    if not filename.endswith(".py"):
        filename += ".py"
    target = BOTS_DIR / filename
    if not target.exists():
        return _json_err(f"الملف غير موجود: {filename}")
    try:
        code = target.read_text(encoding="utf-8")
        return jsonify({"success": True, "code": code})
    except Exception as e:
        return _json_err(str(e), 500)

@app.route("/api/scripts/list")
def api_scripts_list():
    try:
        scripts = [f.name for f in BOTS_DIR.glob("*.py") if f.is_file()]
        return jsonify({"scripts": sorted(scripts)})
    except Exception as e:
        return _json_err(str(e), 500)

@app.route("/api/sysinfo")
def api_sysinfo():
    import platform as pl
    uname = pl.uname()
    py_v = sys.version.split()[0]
    code, model, _ = run_cmd("cat /proc/device-tree/model 2>/dev/null || echo 'Unknown'")
    code2, ip, _ = run_cmd("hostname -I | awk '{print $1}'")
    suspended = ", ".join(_suspended_bots) if _suspended_bots else "None"
    info = {
        "Model": model.strip(),
        "Hostname": uname.node,
        "IP Address": ip.strip(),
        "OS": f"{uname.system} {uname.release}",
        "Architecture": uname.machine,
        "Python": py_v,
        "Pi Bot Server": VERSION,
        "Bots Directory": str(BOTS_DIR),
        "Logs Directory": str(LOGS_DIR),
        "Suspended Bots": suspended,
        "TEMP_WARNING": f"{TEMP_WARNING}°C",
        "TEMP_CRITICAL": f"{TEMP_CRITICAL}°C",
    }
    return jsonify(info)

@app.route("/api/upload", methods=["POST"])
def api_upload():
    if "file" not in request.files:
        return _json_err("No file uploaded")
    f = request.files["file"]
    filename = secure_filename(f.filename)
    if not filename:
        return _json_err("Invalid filename")
    target = BOTS_DIR / filename
    try:
        f.save(str(target))
        return jsonify({"success": True, "message": f"تم رفع {filename}", "path": str(target)})
    except Exception as e:
        return _json_err(str(e), 500)

# ── Package Manager Routes ───────────────────────────────────────
import re as _re

def _safe_pkg_name(name: str) -> bool:
    """Validate package name is safe (no shell injection)."""
    # Allow: letters, digits, hyphen, underscore, dot, ==, >=, <=, ~=, !, space, brackets
    return bool(_re.match(r'^[a-zA-Z0-9_\-\.\[\],=<>!~ ]+$', name))

@app.route("/api/packages/install", methods=["POST"])
def api_packages_install():
    """Stream pip install output as NDJSON."""
    data = request.get_json(silent=True) or {}
    packages_raw = data.get("packages", "").strip()
    upgrade = data.get("upgrade", False)

    if not packages_raw:
        return _json_err("packages required")
    if not _safe_pkg_name(packages_raw):
        return _json_err("Invalid package name (security check failed)")

    packages = packages_raw.split()

    def generate():
        import json as _json
        cmd = [sys.executable, "-m", "pip", "install",
               "--break-system-packages", "--no-cache-dir"]
        if upgrade:
            cmd.append("--upgrade")
        cmd += packages

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            # Stream stdout
            for line in iter(proc.stdout.readline, ""):
                yield _json.dumps({"type": "stdout", "data": line.rstrip()}) + "\n"
            # Stream stderr
            for line in iter(proc.stderr.readline, ""):
                yield _json.dumps({"type": "stderr", "data": line.rstrip()}) + "\n"
            proc.wait()
            success = proc.returncode == 0
            msg = f"{'تم تثبيت' if not upgrade else 'تم تحديث'}: {packages_raw}" if success else f"فشل التثبيت (exit code {proc.returncode})"
            yield _json.dumps({"type": "done", "success": success, "message": msg}) + "\n"
            log.info(f"pip install {packages_raw}: {'OK' if success else 'FAILED'}")
        except Exception as e:
            yield _json.dumps({"type": "done", "success": False, "message": str(e)}) + "\n"

    from flask import Response, stream_with_context
    return Response(stream_with_context(generate()),
                    mimetype="application/x-ndjson",
                    headers={"X-Accel-Buffering": "no",
                             "Cache-Control": "no-cache"})

@app.route("/api/packages/uninstall", methods=["POST"])
def api_packages_uninstall():
    data = request.get_json(silent=True) or {}
    pkg = data.get("package", "").strip()
    if not pkg:
        return _json_err("package required")
    if not _safe_pkg_name(pkg):
        return _json_err("Invalid package name")
    # Prevent removing critical packages
    protected = {"pip", "setuptools", "wheel", "flask", "psutil", "python"}
    if pkg.lower() in protected:
        return _json_err(f"'{pkg}' محمي ولا يمكن حذفه")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "uninstall", "-y",
             "--break-system-packages", pkg],
            capture_output=True, text=True, timeout=60
        )
        success = result.returncode == 0
        output = (result.stdout + result.stderr).strip()
        return jsonify({
            "success": success,
            "message": f"تم حذف '{pkg}'" if success else f"فشل حذف '{pkg}'",
            "output": output,
        })
    except Exception as e:
        return _json_err(str(e), 500)

@app.route("/api/packages/list")
def api_packages_list():
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "list", "--format=json"],
            capture_output=True, text=True, timeout=30
        )
        import json as _json
        raw = _json.loads(result.stdout)
        packages = [{"name": p["name"], "version": p["version"]} for p in raw]
        return jsonify({"packages": packages, "count": len(packages)})
    except Exception as e:
        return _json_err(str(e), 500)

# Error handlers
@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404

@app.errorhandler(500)
def server_error(e):
    return jsonify({"error": "Internal server error", "detail": str(e)}), 500

@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": "File too large (max 10MB)"}), 413

# ─────────────────────────────────────────────────────────────────
# SECTION 11: GRACEFUL SHUTDOWN
# ─────────────────────────────────────────────────────────────────
def shutdown_handler(signum, frame):
    log.info("🛑 Shutting down Pi Bot Server...")
    global _thermal_watchdog_active
    _thermal_watchdog_active = False
    with BOT_LOCK:
        for name, proc in BOT_PROCESSES.items():
            if proc.poll() is None:
                log.info(f"  Stopping bot: {name}")
                proc.terminate()
    log.info("✅ Shutdown complete.")
    sys.exit(0)

signal.signal(signal.SIGINT,  shutdown_handler)
signal.signal(signal.SIGTERM, shutdown_handler)

# ─────────────────────────────────────────────────────────────────
# SECTION 12: ENTRY POINT
# ─────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Pi Bot Server - Raspberry Pi 3B Bot Manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(__doc__ or "")
    )
    parser.add_argument("--setup", action="store_true", help="Run full system setup")
    parser.add_argument("--port", type=int, default=8080, help="Dashboard port (default: 8080)")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--debug", action="store_true", help="Enable Flask debug mode")
    args = parser.parse_args()

    # ── Directories
    for d in [BASE_DIR, BOTS_DIR, LOGS_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    # ── Setup mode
    if args.setup:
        setup_system()
        sys.exit(0)

    # ── Print banner
    print(f"""
╔══════════════════════════════════════════════════════╗
║          🍓 Pi Bot Server v{VERSION}                  ║
╠══════════════════════════════════════════════════════╣
║  Dashboard : http://{args.host}:{args.port}
║  Bots dir  : {BOTS_DIR}
║  Logs dir  : {LOGS_DIR}
║  Temp warn : {TEMP_WARNING}°C  |  Critical: {TEMP_CRITICAL}°C
╚══════════════════════════════════════════════════════╝
""")

    # ── Start thermal watchdog
    wdt = threading.Thread(target=thermal_watchdog, daemon=True, name="thermal-watchdog")
    wdt.start()
    log.info("🌡 Thermal watchdog started")

    # ── Write PID file
    try:
        PID_FILE.write_text(str(os.getpid()))
    except Exception:
        pass

    # ── Start Flask
    log.info(f"🚀 Starting dashboard on http://{args.host}:{args.port}")
    try:
        app.run(
            host=args.host,
            port=args.port,
            debug=args.debug,
            use_reloader=False,   # prevent double-start in production
            threaded=True,
        )
    except OSError as e:
        log.error(f"Cannot start server: {e}")
        log.error(f"Try a different port: python3 pi_bot_server.py --port 9090")
        sys.exit(1)

if __name__ == "__main__":
    main()
