"""Allow running the probe CLI via `python -m agentlens.probe`."""

from __future__ import annotations

from agentlens.probe.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
