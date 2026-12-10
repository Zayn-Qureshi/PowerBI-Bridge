"""Run a helper program (node, pbiviz, npm, git, powershell) safely from inside an MCP server.

- stdin is closed: the server's own stdin is the AI app's connection, and a child that reads it hangs (or eats
  protocol messages).
- On timeout the whole process tree is killed: a .cmd wrapper leaves its node child running otherwise, and that
  child keeps the output pipes open so the call never returns.
"""
from __future__ import annotations

import os
import subprocess
from typing import Optional

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(cmd: list[str], timeout: float = 60, cwd: Optional[str] = None, env: Optional[dict] = None
        ) -> subprocess.CompletedProcess:
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        try:
            out, err = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                       capture_output=True, creationflags=NO_WINDOW)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
