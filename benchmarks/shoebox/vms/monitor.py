"""Sends one command to a VM's QEMU monitor and prints the answer without the line editor's echo.
   vms/monitor.py legacy "hostfwd_remove n0 tcp:127.0.0.1:14566" """
import os
import re
import socket
import sys
import time

sock = os.path.join(os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench")), "run", f"{sys.argv[1]}.monitor")
s = socket.socket(socket.AF_UNIX)
s.connect(sock)
time.sleep(0.3)
s.recv(65536)
s.send((sys.argv[2] + "\n").encode())
time.sleep(0.5)
out = s.recv(65536).decode(errors="replace")
out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)
print("\n".join(l for l in out.splitlines()[1:] if l.strip() and not l.startswith("(qemu)")))
