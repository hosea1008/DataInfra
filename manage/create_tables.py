#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3"]
# ///
"""交互式创建 InfraDescription.md 中的基础表（不创建动态 s_... 列）。

运行：uv run manage/create_tables.py
或：uv venv && uv pip install psycopg2-binary && .venv/bin/python manage/create_tables.py

UUID 使用 PostgreSQL UUID；相机目录列表和 lerobot_meta 使用 JSONB。
create_time 使用 TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP，并把当前数据库的默认
时区设为 Asia/Shanghai（新连接生效；客户端显式指定的时区仍可覆盖该设置）。
不生成 UUID，以便调用方在不同表中使用同一标识；不添加跨表外键，以允许各步骤
独立写入。状态默认 FALSE，计数默认 0，其余业务信息允许后续补充。

所有操作在同一事务内完成。已有表会检查基础列名及类型，允许额外的版本列；
将旧的相机列表 text[] 转为 JSONB 数组，并将 dataset_type 限定为 64 个字符。
重复运行保留已有统计值。
"""

import argparse
import json
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "DBInfo.json"

# (列名, PostgreSQL 类型, 创建约束/默认值)。类型同时用于检查已有表。
TABLES = {
    "status": [
        ("lerobot_uuid", "uuid", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("dataset_name", "text", ""),
        ("lerobot_path", "text", ""),
        ("download_finish", "boolean", "NOT NULL DEFAULT FALSE"),
        ("register_finish", "boolean", "NOT NULL DEFAULT FALSE"),
    ],
    "lerobot_episode": [
        ("lerobot_uuid", "uuid", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("lerobot_path", "text", ""),
        ("episode_count", "bigint", "CHECK (episode_count >= 0)"),
        ("episodes_uuid_list", "uuid[]", ""),
        ("lerobot_meta", "jsonb", ""),
        ("dataset_name", "text", ""),
        ("top_cam_name", "text", ""),
        ("left_cam_name", "text", ""),
        ("right_cam_name", "text", ""),
        ("cam_name_list", "jsonb", "DEFAULT '[]'::jsonb"),
    ],
    "status_statistic": [
        ("download_finish", "bigint", "NOT NULL DEFAULT 0 CHECK (download_finish >= 0)"),
        ("register_finish", "bigint", "NOT NULL DEFAULT 0 CHECK (register_finish >= 0)"),
    ],
    "data": [
        ("episode_uuid", "uuid", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("lerobot_uuid", "uuid", ""),
        ("lerobot_path", "text", ""),
        ("in_lerobot_episode_id", "bigint", "CHECK (in_lerobot_episode_id >= 0)"),
        ("dataset_name", "text", ""),
        ("origin_video_fps", "double precision", "CHECK (origin_video_fps >= 0)"),
        ("origin_video_duration_s", "double precision", "CHECK (origin_video_duration_s >= 0)"),
        ("origin_video_frame_count", "bigint", "CHECK (origin_video_frame_count >= 0)"),
        ("has_wrist_cam", "boolean", ""),
        ("has_body", "boolean", ""),
        ("dataset_type", "character varying(64)", ""),
    ],
    "step_key": [
        ("step_key", "text", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("step_explain", "text", ""),
    ],
    "version_info": [
        ("version_key", "text", "PRIMARY KEY"),
        ("version_no", "text", "NOT NULL"),
        ("step_key", "text", "NOT NULL"),
        ("version_note", "text", ""),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("created_data_columns", "text[]", "NOT NULL DEFAULT '{}'::text[]"),
    ],
    "column_info": [
        ("column_key", "text", "PRIMARY KEY"),
        ("column_name", "text", "NOT NULL"),
        ("step_key", "text", "NOT NULL"),
        ("version_no", "text", "NOT NULL"),
        ("column_note", "text", ""),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
    ],
}


def choose_database(config_path):
    with config_path.open(encoding="utf-8") as file:
        config = json.load(file)
    if not isinstance(config, dict) or not config:
        raise ValueError("DBInfo.json 必须是非空的数据库配置对象")
    names = list(config)
    print("请选择要建立基础表的数据库：")
    for index, name in enumerate(names, 1):
        entry = config[name]
        if not isinstance(entry, dict):
            raise ValueError(f"{name} 的连接配置必须是对象")
        required = {"host", "port", "user", "password", "dbname"}
        if missing := required - entry.keys():
            raise ValueError(f"{name} 缺少配置项：{', '.join(sorted(missing))}")
        print(f"  {index}. {name} ({entry['host']}:{entry['port']}/{entry['dbname']})")
    while True:
        choice = input("输入序号或配置名（q 退出）：").strip()
        if choice.lower() == "q":
            return None
        if choice in config:
            name = choice
        elif choice.isascii() and choice.isdigit() and 1 <= int(choice) <= len(names):
            name = names[int(choice) - 1]
        else:
            print("无效选择，请重新输入。")
            continue
        return name, config[name]


def migrate_registration_columns(cur):
    """迁移旧建表脚本的两列；新库由 TABLES 直接创建。"""
    cur.execute("""
        SELECT table_name, udt_name, character_maximum_length, column_default
          FROM information_schema.columns
         WHERE table_schema = 'public' AND (table_name, column_name) IN
               (('lerobot_episode', 'cam_name_list'), ('data', 'dataset_type'))
    """)
    for table, typ, length, default in cur.fetchall():
        if table == "lerobot_episode":
            if typ == "_text":
                cur.execute("ALTER TABLE public.lerobot_episode ALTER COLUMN cam_name_list DROP DEFAULT")
                cur.execute("""ALTER TABLE public.lerobot_episode ALTER COLUMN cam_name_list
                               TYPE jsonb USING to_jsonb(cam_name_list)""")
            if typ == "_text" or (typ == "jsonb" and default != "'[]'::jsonb"):
                cur.execute("""ALTER TABLE public.lerobot_episode ALTER COLUMN cam_name_list
                               SET DEFAULT '[]'::jsonb""")
        elif typ == "varchar" and length is None:
            cur.execute("LOCK TABLE public.data IN ACCESS EXCLUSIVE MODE")
            cur.execute("SELECT 1 FROM public.data WHERE length(dataset_type) > 64 LIMIT 1")
            if cur.fetchone():
                raise ValueError("已有 dataset_type 超过 64 个字符，无法无损迁移")
            cur.execute("ALTER TABLE public.data ALTER COLUMN dataset_type TYPE varchar(64)")


def create_tables(conn):
    """创建并验证 public 中的基础表；调用者负责提交或回滚。"""
    with conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '10s'")
        cur.execute("SET LOCAL statement_timeout = '120s'")
        cur.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
        cur.execute("SET LOCAL search_path TO public")
        # 防止两个初始化脚本同时执行统计行的初始化。
        cur.execute("SELECT pg_advisory_xact_lock(5432, 20261116)")
        cur.execute("SELECT current_database()")
        database = cur.fetchone()[0]
        cur.execute(sql.SQL("ALTER DATABASE {} SET timezone TO 'Asia/Shanghai'").format(
            sql.Identifier(database)
        ))
        migrate_registration_columns(cur)
        for table, columns in TABLES.items():
            definitions = sql.SQL(", ").join(
                sql.SQL("{} {} {}").format(sql.Identifier(name), sql.SQL(dtype), sql.SQL(extra))
                for name, dtype, extra in columns
            )
            cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS public.{} ({})").format(
                sql.Identifier(table), definitions
            ))
            cur.execute("""
                SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
                FROM pg_catalog.pg_attribute a
                JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = %s
                  AND a.attnum > 0 AND NOT a.attisdropped
            """, (table,))
            actual = dict(cur.fetchall())
            for name, dtype, _ in columns:
                if actual.get(name) != dtype:
                    raise ValueError(
                        f"public.{table}.{name}: 期望 {dtype}，"
                        f"实际 {actual.get(name, '缺少该列')}；请单独迁移已有结构"
                    )

        # 常量唯一索引保证最多一行，无需增加文档之外的辅助列。
        cur.execute("LOCK TABLE public.status_statistic IN EXCLUSIVE MODE")
        cur.execute("SELECT count(*) FROM public.status_statistic")
        if cur.fetchone()[0] > 1:
            raise ValueError("status_statistic 已有多行，无法作为单行统计表使用")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS status_statistic_single_row
                       ON public.status_statistic ((TRUE))""")
        cur.execute("SELECT 1 FROM public.status_statistic LIMIT 1")
        if cur.fetchone() is None:
            cur.execute("""
                INSERT INTO public.status_statistic (download_finish, register_finish)
                SELECT count(*) FILTER (WHERE download_finish),
                       count(*) FILTER (WHERE register_finish)
                FROM public.status
            """)
        for table, column in (
            ("status", "dataset_name"),
            ("lerobot_episode", "dataset_name"),
            ("data", "lerobot_uuid"),
            ("data", "dataset_name"),
        ):
            cur.execute(sql.SQL("CREATE INDEX IF NOT EXISTS {} ON public.{} ({})").format(
                sql.Identifier(f"{table}_{column}_idx"),
                sql.Identifier(table), sql.Identifier(column),
            ))
        # 文档提到 reader 用户：若已存在，授予这些新表的读取权限，不创建账号。
        cur.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'reader'")
        if cur.fetchone():
            cur.execute("GRANT USAGE ON SCHEMA public TO reader")
            cur.execute(sql.SQL("GRANT SELECT ON TABLE {} TO reader").format(
                sql.SQL(", ").join(sql.Identifier("public", table) for table in TABLES)
            ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="数据库配置路径，默认使用仓库根目录的 DBInfo.json")
    args = parser.parse_args()
    try:
        selected = choose_database(args.config)
        if selected is None:
            print("已退出。")
            return 0
        name, params = selected
        print(f"正在初始化 {name} 的 public schema …")
        # with conn 管理事务，finally 保证物理连接关闭。
        conn = psycopg2.connect(**{**params, "connect_timeout": 5})
        try:
            with conn:
                create_tables(conn)
        finally:
            conn.close()
        print(f"完成：{', '.join(TABLES)}。统计行已就绪，未创建动态版本列。")
        return 0
    except (OSError, ValueError, psycopg2.Error) as exc:
        print(f"初始化失败（数据库事务未提交）：{exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
