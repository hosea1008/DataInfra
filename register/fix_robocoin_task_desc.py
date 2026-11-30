#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3"]
# ///
"""回填 RoboCOIN 的原始任务描述。用法：python register/fix_robocoin_task_desc.py test_env"""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values
from register_robocoin import DATASET, DBINFO


def read_descriptions(lerobot_path):
    source = Path(lerobot_path) / "meta" / "episodes.jsonl"
    descriptions = {}
    with source.open(encoding="utf-8") as rows:
        for line_number, line in enumerate(rows, 1):
            try:
                record = json.loads(line)
                index, tasks = record["episode_index"], record["tasks"]
                if type(index) is not int or index < 0 or index in descriptions:
                    raise ValueError(f"episode_index 无效或重复：{index!r}")
                if not (
                    isinstance(tasks, list)
                    and len(tasks) == 1
                    and isinstance(tasks[0], str)
                    and tasks[0].strip()
                ):
                    raise ValueError(f"episode {index} 的 tasks 应含一条非空文本")
                descriptions[index] = tasks[0]
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError(f"{source} 第 {line_number} 行：{exc}") from exc
    return descriptions


def backfill(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '10s'")
        cur.execute(
            "SELECT DISTINCT lerobot_path FROM public.data WHERE dataset_name=%s",
            (DATASET,),
        )
        paths = [row[0] for row in cur]
        if not paths:
            raise ValueError(f"data 表中找不到 {DATASET}")
        cur.execute("""
            CREATE TEMP TABLE task_source (
                lerobot_path text NOT NULL, episode_index integer NOT NULL, task_desc text NOT NULL,
                PRIMARY KEY (lerobot_path, episode_index)
            ) ON COMMIT DROP
        """)
        for path in paths:
            descriptions = read_descriptions(path)
            execute_values(
                cur,
                "INSERT INTO task_source VALUES %s",
                [(path, i, desc) for i, desc in descriptions.items()],
                page_size=1000,
            )
        cur.execute("ANALYZE task_source")

        # 读取磁盘完毕后再锁定目标表，保证校验、更新和复核使用同一批记录。
        cur.execute("LOCK TABLE public.data IN SHARE ROW EXCLUSIVE MODE")
        cur.execute(
            """
            SELECT d.lerobot_path, d.in_lerobot_episode_id
            FROM public.data d LEFT JOIN task_source s
              ON (d.lerobot_path, d.in_lerobot_episode_id) = (s.lerobot_path, s.episode_index)
            WHERE d.dataset_name = %s GROUP BY d.lerobot_path, d.in_lerobot_episode_id
            HAVING count(*) <> 1 OR count(s.episode_index) <> 1 LIMIT 1
        """,
            (DATASET,),
        )
        invalid = cur.fetchone()
        if invalid:
            raise ValueError(f"数据库记录重复或源文件缺少对应 episode：{invalid}")

        cur.execute(
            """
            UPDATE public.data d SET origin_task_desc = s.task_desc
            FROM task_source s WHERE d.dataset_name = %s
              AND (d.lerobot_path, d.in_lerobot_episode_id) = (s.lerobot_path, s.episode_index)
              AND d.origin_task_desc IS DISTINCT FROM s.task_desc
        """,
            (DATASET,),
        )
        updated = cur.rowcount
        cur.execute(
            """
            SELECT count(*), count(DISTINCT d.lerobot_path),
                   count(*) FILTER (WHERE d.origin_task_desc IS DISTINCT FROM s.task_desc)
            FROM public.data d JOIN task_source s
              ON (d.lerobot_path, d.in_lerobot_episode_id) = (s.lerobot_path, s.episode_index)
            WHERE d.dataset_name = %s
        """,
            (DATASET,),
        )
        total, robots, differences = cur.fetchone()
        if not total or differences:
            raise ValueError(
                f"回填复核失败：匹配 {total} 行，描述不一致 {differences} 行"
            )
    return robots, total, updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=("test_env", "production_env"))
    parser.add_argument("--config", type=Path, default=DBINFO)
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))[args.environment]
        with closing(psycopg2.connect(**config, connect_timeout=5)) as conn:
            robots, total, updated = backfill(conn)
    except (OSError, ValueError, KeyError, psycopg2.Error) as exc:
        print(f"回填失败：{exc}", file=sys.stderr)
        return 1
    print(
        f"{args.environment}：核对 {robots} 个 LeRobot、{total} 个 episode，更新 {updated} 行。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
