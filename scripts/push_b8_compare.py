r"""Đẩy sản lượng chuyền treo sang module Đối chiếu sản lượng (general-dept).

Usage (từ thư mục gốc project, trên server XN):
    .venv\Scripts\python.exe scripts\push_b8_compare.py                  # N ngày gần nhất (B8_COMPARE_LOOKBACK_DAYS)
    .venv\Scripts\python.exe scripts\push_b8_compare.py --from 2026-09-01 --to 2026-11-30   # backfill
    .venv\Scripts\python.exe scripts\push_b8_compare.py --dry-run --from 2026-11-24 --to 2026-11-30  # chỉ in, không gửi

Đọc cấu hình từ .env (B8_COMPARE_API_URL, B8_COMPARE_API_KEY, APP_UNIT/QLCL_DON_VI).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import b8_compare_push as push  # noqa: E402  (app/__init__ nạp .env)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # console Windows cp1252
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="date_from", type=date.fromisoformat)
    ap.add_argument("--to", dest="date_to", type=date.fromisoformat)
    ap.add_argument("--dry-run", action="store_true", help="Chỉ đọc MES và in số dòng, không gửi")
    args = ap.parse_args()

    date_to = args.date_to or date.today()
    date_from = args.date_from or date_to - timedelta(days=push.LOOKBACK_DAYS - 1)
    print(f"Đơn vị: {push.APP_UNIT} · {date_from} → {date_to} · đích: {push.API_URL or '(chưa cấu hình)'}")

    if args.dry_run:
        rows = push.collect_rows(date_from, date_to)
        for r in rows[:20]:
            print(f"  {r['ngay_sx']}  tổ {r['line_no']}  {r['style_no']:<12} {r['mono']:<30} {r['qty']}")
        print(f"Tổng {len(rows)} dòng (dry-run, không gửi)")
        return 0

    result = push.push_range(date_from, date_to)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
