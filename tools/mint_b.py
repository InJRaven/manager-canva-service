"""Pure-Python Castle.io request token (`B`) minter CLI for Canva invite flow.

Usage:
  uv run python tools/mint_b.py
  uv run python tools/mint_b.py --cid <__cuid_cookie>
  uv run python tools/mint_b.py --verify
  uv run python tools/mint_b.py --decode <B_token>
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from castle_codec import _cli, decode_castle_token, encode_castle_token, mint_castle_token

__all__ = ["mint_castle_token", "decode_castle_token", "encode_castle_token"]

if __name__ == "__main__":
    _cli()

