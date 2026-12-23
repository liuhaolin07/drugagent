"""Compatibility CLI entry point: `python run.py "EGFR 抑制剂"`."""
from drugagent.cli import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
