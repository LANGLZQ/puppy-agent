#!/usr/bin/env python3
import subprocess, sys
cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
       "--name", "puppy-agent", "--collect-all", "agentcore", "puppy_agent.py"]
print("Running:", " ".join(cmd)); raise SystemExit(subprocess.call(cmd))
