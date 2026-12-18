"""MT-Laser 云端平台账户初始化工具（命令行导入，仓库不硬编码任何明文密码）。

用法示例：
  python web/server/init_accounts.py --db /var/lib/mt-laser-web/mt_laser.db --json /tmp/accounts.json
  或通过 stdin 传入 JSON 数组：
  [{"username": "admin", "password": "...", "role": "admin", "display_name": "管理员"}]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import WebDatabase


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="初始化或更新 MT-Laser Web 账户（PBKDF2-SHA256 哈希存储）")
    parser.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    parser.add_argument("--json", dest="json_file", default="", help="账户 JSON 文件路径（留空则从 stdin 读取）")
    args = parser.parse_args(argv)

    raw = Path(args.json_file).read_text(encoding="utf-8") if args.json_file else sys.stdin.read()
    accounts = json.loads(raw)
    if not isinstance(accounts, list):
        raise SystemExit("账户数据必须是 JSON 数组")

    db = WebDatabase(args.db)
    for item in accounts:
        db.upsert_user(
            username=str(item["username"]),
            password=str(item["password"]),
            role=str(item["role"]),
            display_name=str(item.get("display_name") or item["username"]),
        )
    print(f"已同步 {len(accounts)} 个账户至 {args.db}：")
    for u in db.list_users():
        print(f"  - {u['username']} ({u['role']}) [{u['display_name']}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
