#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3"]
# ///
"""交互式创建 InfraDescription.md 中的基础表（不创建动态 s_... 列）。

运行：uv run manage/create_tables.py
或：uv venv && uv pip install psycopg2-binary && .venv/bin/python manage/create_tables.py

标识列使用 PostgreSQL UUID；episode UUID 列表、相机目录列表和元数据使用 JSONB。
create_time 使用 TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP，并把当前数据库的默认
时区设为 Asia/Shanghai（新连接生效；客户端显式指定的时区仍可覆盖该设置）。
不生成 UUID，以便调用方在不同表中使用同一标识；不添加跨表外键，以允许各步骤
独立写入。状态默认 FALSE，计数默认 0。

所有操作在同一事务内完成。已有表会检查基础列名及类型，允许额外的版本列；
迁移已有基础列的类型、JSONB 默认值和非空约束，并建立注册所需的唯一索引。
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
        ("dataset_name", "text", "NOT NULL"),
        ("lerobot_path", "text", "NOT NULL"),
        ("download_finish", "boolean", "NOT NULL DEFAULT FALSE"),
        ("register_finish", "boolean", "NOT NULL DEFAULT FALSE"),
    ],
    "lerobot_episode": [
        ("lerobot_uuid", "uuid", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("lerobot_path", "text", "NOT NULL"),
        ("episode_count", "integer", "NOT NULL CHECK (episode_count >= 0)"),
        ("episodes_uuid_list", "jsonb", "NOT NULL DEFAULT '[]'::jsonb"),
        ("lerobot_meta", "jsonb", "NOT NULL DEFAULT '{}'::jsonb"),
        ("dataset_name", "text", "NOT NULL"),
        ("top_cam_name", "text", ""),
        ("left_cam_name", "text", ""),
        ("right_cam_name", "text", ""),
        ("cam_name_list", "jsonb", "DEFAULT '[]'::jsonb"),
        ("y_zone_data_root", "text", ""),
    ],
    "status_statistic": [
        ("download_finish", "bigint", "NOT NULL DEFAULT 0 CHECK (download_finish >= 0)"),
        ("register_finish", "bigint", "NOT NULL DEFAULT 0 CHECK (register_finish >= 0)"),
    ],
    "data": [
        ("episode_uuid", "uuid", "PRIMARY KEY"),
        ("create_time", "timestamp with time zone", "NOT NULL DEFAULT CURRENT_TIMESTAMP"),
        ("lerobot_uuid", "uuid", ""),
        ("lerobot_path", "text", "NOT NULL"),
        ("in_lerobot_episode_id", "integer", "NOT NULL CHECK (in_lerobot_episode_id >= 0)"),
        ("dataset_name", "text", "NOT NULL"),
        ("origin_video_fps", "double precision", "NOT NULL CHECK (origin_video_fps >= 0)"),
        ("origin_video_duration_s", "double precision", "NOT NULL CHECK (origin_video_duration_s >= 0)"),
        ("origin_video_frame_count", "integer", "NOT NULL CHECK (origin_video_frame_count >= 0)"),
        ("origin_task_desc", "text", ""),
        ("exported_versions", "jsonb", "DEFAULT '[]'::jsonb"),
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
        ("created_data_columns", "jsonb", "NOT NULL DEFAULT '[]'::jsonb"),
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


def choose_database(config_path, prompt="请选择要建立基础表的数据库："):
    with config_path.open(encoding="utf-8") as file:
        config = json.load(file)
    if not isinstance(config, dict) or not config:
        raise ValueError("DBInfo.json 必须是非空的数据库配置对象")
    names = list(config)
    print(prompt)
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


def migrate_registration_columns(cur, table, columns):
    """在一次 ALTER TABLE 内应用已知迁移；类型溢出、NULL 或重复键会回滚事务。"""
    cur.execute("""
        SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
    """, (f"public.{table}",))
    actual = {name: (typ, required, default) for name, typ, required, default in cur}
    changes = []
    for name, dtype, extra in columns:
        if name not in actual:
            if (table, name) in {
                ("data", "origin_task_desc"),
                ("data", "exported_versions"),
                ("lerobot_episode", "y_zone_data_root"),
            }:
                changes.append(sql.SQL("ADD COLUMN {} {} {}").format(
                    sql.Identifier(name), sql.SQL(dtype), sql.SQL(extra)
                ))
                continue
            raise ValueError(f"public.{table} 缺少列 {name}")
        typ, required, default = actual[name]
        col = sql.Identifier(name)
        alter = sql.SQL("ALTER COLUMN {} ").format(col)
        if typ != dtype:
            if (table, name, typ) in {
                ("lerobot_episode", "episodes_uuid_list", "uuid[]"),
                ("lerobot_episode", "cam_name_list", "text[]"),
                ("version_info", "created_data_columns", "text[]"),
            }:
                changes.append(alter + sql.SQL("DROP DEFAULT"))
                changes.append(alter + sql.SQL("TYPE jsonb USING to_jsonb({})").format(col))
            elif (table, name, typ) == ("data", "dataset_type", "character varying"):
                cur.execute("LOCK TABLE public.data IN ACCESS EXCLUSIVE MODE")
                cur.execute("SELECT 1 FROM public.data WHERE length(dataset_type) > 64 LIMIT 1")
                if cur.fetchone():
                    raise ValueError("已有 dataset_type 超过 64 个字符，无法无损迁移")
                changes.append(alter + sql.SQL("TYPE varchar(64)"))
            elif (table, name, typ) in {
                ("lerobot_episode", "episode_count", "bigint"),
                ("data", "in_lerobot_episode_id", "bigint"),
                ("data", "origin_video_frame_count", "bigint"),
                ("data", "origin_video_fps", "real"),
                ("data", "origin_video_duration_s", "real"),
            }:
                changes.append(alter + sql.SQL("TYPE ") + sql.SQL(dtype))
            else:
                raise ValueError(f"public.{table}.{name}: 期望 {dtype}，实际 {typ}，请核实迁移方式")
        if dtype == "jsonb" and "DEFAULT " in extra:
            expected = extra.split("DEFAULT ", 1)[1]
            if typ != dtype or default != expected:
                changes.append(alter + sql.SQL("SET DEFAULT ") + sql.SQL(expected))
        if "NOT NULL" in extra and not required:
            changes.append(alter + sql.SQL("SET NOT NULL"))
    if changes:
        cur.execute(sql.SQL("ALTER TABLE {} {}").format(
            sql.Identifier("public", table), sql.SQL(", ").join(changes)
        ))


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
        for table, columns in TABLES.items():
            definitions = sql.SQL(", ").join(
                sql.SQL("{} {} {}").format(sql.Identifier(name), sql.SQL(dtype), sql.SQL(extra))
                for name, dtype, extra in columns
            )
            cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS public.{} ({})").format(
                sql.Identifier(table), definitions
            ))
            migrate_registration_columns(cur, table, columns)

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
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS data_path_episode_uidx
                       ON public.data (lerobot_path, in_lerobot_episode_id)""")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS data_uuid_episode_uidx
                       ON public.data (lerobot_uuid, in_lerobot_episode_id)""")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS lerobot_episode_path_uidx
                       ON public.lerobot_episode (lerobot_path)""")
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
