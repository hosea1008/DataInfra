#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3"]
# ///
"""交互式创建一个管线步骤。运行：uv run manage/create_stepkey.py"""

import sys
from contextlib import closing

import psycopg2

from create_tables import DEFAULT_CONFIG, choose_database


def insert_step(cur, key, explain):
    # 部分环境的旧表没有唯一索引。将查重和插入串行化，普通查询仍可执行。
    cur.execute("LOCK TABLE public.step_key IN SHARE ROW EXCLUSIVE MODE")
    cur.execute(
        """
        INSERT INTO public.step_key (step_key, step_explain)
        SELECT %s, %s
        WHERE NOT EXISTS (SELECT 1 FROM public.step_key WHERE step_key = %s)
        """,
        (key, explain, key),
    )
    return cur.rowcount == 1


def main():
    try:
        selected = choose_database(DEFAULT_CONFIG, "请选择要创建 step_key 的数据库：")
        if selected is None:
            return 0
        name, params = selected
        while True:
            key = input("请输入 step_key 名称：").strip()
            if key:
                break
            print("step_key 名称不能为空。")
        explain = input("请输入步骤注释（可留空）：").strip() or None

        with closing(psycopg2.connect(**params, connect_timeout=5)) as conn:
            with conn, conn.cursor() as cur:
                created = insert_step(cur, key, explain)
        if not created:
            print(f"{name} 中已存在 step_key {key!r}。", file=sys.stderr)
            return 1
        print(f"已在 {name} 创建 step_key {key!r}。")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。", file=sys.stderr)
        return 130
    except (OSError, ValueError, psycopg2.Error) as exc:
        print(f"创建失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
