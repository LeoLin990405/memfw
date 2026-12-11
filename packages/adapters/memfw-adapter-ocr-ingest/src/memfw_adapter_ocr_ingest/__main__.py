"""Module entry point for ``python -m memfw_adapter_ocr_ingest``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
