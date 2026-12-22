#!/bin/sh
# Checks the walls around strategy code from the inside: no network, no keys, nothing to write to.
set -eu
cd "$(dirname "$0")/.."

docker compose up --detach --wait sandbox sandbox-live
for service in sandbox sandbox-live; do
  docker compose exec --no-TTY "$service" python - <<'PYTHON'
import os
import socket
from pathlib import Path

problems = []
if keys := [name for name in os.environ if name.startswith("TRADING_") or "PASSWORD" in name]:
    problems.append(f"it can read {keys}")
if os.getuid() == 0:
    problems.append("it runs as root")
if (cards := [name for _, name in socket.if_nameindex() if name != "lo"]):
    problems.append(f"it has a network: {cards}")
for address in (("1.1.1.1", 443), ("postgres", 5432)):
    try:
        socket.create_connection(address, timeout=2).close()
        problems.append(f"it reached {address[0]}")
    except OSError:
        pass
for folder in ("/app", "/app/.venv", "/etc", "/var/tmp"):
    try:
        (Path(folder) / "written").write_text("x")
        problems.append(f"it can write to {folder}")
    except OSError:
        pass
status = Path("/proc/self/status").read_text()
if "CapEff:\t0000000000000000" not in status or "NoNewPrivs:\t1" not in status:
    problems.append("it has more rights than it needs")
raise SystemExit("\n".join(problems) if problems else None)
PYTHON
  echo "$service: closed"
done
