"""Compatibility entry point: `python web.py` or `uvicorn web:app`."""
from drugagent.web import app, main

__all__ = ["app", "main"]

if __name__ == "__main__":
    main()
