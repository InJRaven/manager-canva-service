"""Pure-Python Canva Fingerprint (`F` token, module 421141) minter CLI.

Usage:
  uv run python tools/mint_f.py
  uv run python tools/mint_f.py --cid <__cuid_cookie>
  uv run python tools/mint_f.py --decode <F_token>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from castle_codec import decode_f_token, encode_f_token, mint_f_token

__all__ = ["mint_f_token", "decode_f_token", "encode_f_token"]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Canva Fingerprint (`F` token, module 421141) Dissector and Pure-Python Minter"
    )
    parser.add_argument("--decode", metavar="TOKEN", help="Decode an F token into JSON")
    parser.add_argument("--cid", help="Optional __cuid cookie for deterministic rrs/rrsid UUIDs")
    args = parser.parse_args()

    if args.decode:
        print(json.dumps(decode_f_token(args.decode.strip()), indent=2, ensure_ascii=False))
        return

    print(mint_f_token(cid=args.cid))


if __name__ == "__main__":
    main()

