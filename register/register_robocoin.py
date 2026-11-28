#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3"]
# ///
"""注册 RoboCOIN_standard_v3。默认只校验磁盘数据；--apply 写 production_env。

每个 episode 使用未裁剪的 length 和视频 FPS。UUID 按数据集、子库名及
episode_index 稳定生成。四张表在同一个事务内更新，重跑会核对已注册内容。
"""

import argparse
import json
import math
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import psycopg2
from psycopg2.extras import Json, execute_values

ROOT = Path("/mnt/sfs_turbo/public/datasets/robocoin/standard_v3")
DBINFO = Path(__file__).resolve().parents[1] / "DBInfo.json"
DATASET = "RoboCOIN_standard_v3"
DATASET_TYPE = "真机"
HEAD = "observation.images.head"
LEFT = "observation.images.left_wrist"
RIGHT = "observation.images.right_wrist"


@dataclass
class Unit:
    path: Path
    info: dict
    cameras: list[str]
    left: str | None
    right: str | None
    has_body: bool
    fps: float
    # 按 episode_index 排序，每项是 (episode_index, 原始帧数, 是否有腕部相机)。
    episodes: list[tuple[int, int, bool]]


def read_json(path):
    return json.loads(path.read_bytes())


def read_unit(path):
    meta = path / "meta"
    info = read_json(meta / "info.json")
    if info["codebase_version"] != "v3.0":
        raise ValueError("不是 LeRobot v3.0")
    cameras = sorted(p.name for p in (path / "videos").iterdir() if p.is_dir())
    features = info["features"]
    if set(cameras) != {k for k, v in features.items() if v["dtype"] == "video"}:
        raise ValueError("videos 目录与 info.json 的视频字段不一致")
    if HEAD not in cameras or set(cameras) - {HEAD, LEFT, RIGHT}:
        raise ValueError(f"相机角色需要确认：{cameras}")
    fps = features[HEAD]["info"]["video.fps"]
    if not math.isfinite(fps) or fps <= 0 or any(
        features[k]["info"]["video.fps"] != fps for k in cameras
    ):
        raise ValueError("相机 FPS 无效或不一致")
    left = LEFT if LEFT in cameras else None
    right = RIGHT if RIGHT in cameras else None
    review = meta / "qc/camera_review.json"
    if review.exists() and read_json(review)["wrist_swap"]:
        left, right = right, left

    has_body = any(field["slot"] in {"waist", "mobile"} for field in info["custom"]["state_fields"])
    episodes = []
    with (meta / "episodes.jsonl").open(encoding="utf-8") as src:
        for line_no, line in enumerate(src, 1):
            ep = json.loads(line)
            index, frames = ep["episode_index"], ep["length"]
            if type(index) is not int or type(frames) is not int or frames <= 0:
                raise ValueError(f"episodes.jsonl 第 {line_no} 行的集号或帧数无效")
            views = set(ep["selected_views"])
            if "head" not in views or any("observation.images." + role not in cameras for role in views):
                raise ValueError(f"episode {index} 的相机与磁盘目录不一致")
            episodes.append((index, frames, bool(views & {"left_wrist", "right_wrist"})))
    episodes.sort()
    if not episodes or len(episodes) != info["total_episodes"] or any(
        index != n for n, (index, _, _) in enumerate(episodes)
    ):
        raise ValueError("集号缺失、重复或集数与 info.json 不一致")
    if sum(frames for _, frames, _ in episodes) != info["total_frames"]:
        raise ValueError("逐集原始帧数之和与 info.json 不一致")
    return Unit(path.resolve(strict=True), info, cameras, left, right, has_body, fps, episodes)


def read_release():
    manifest = read_json(ROOT.parent / "control/format_v3/datasets.json")
    dirs = {p.name: p for p in ROOT.iterdir() if p.is_dir()}
    if not dirs or len(manifest) != len(dirs) or {r["unit"] for r in manifest} != dirs.keys():
        raise ValueError("standard_v3 的子目录与全量发布清单不一致")
    units = []
    for record in manifest:
        path = dirs[record["unit"]]
        try:
            unit = read_unit(path)
            if (len(unit.episodes), unit.info["total_frames"], unit.fps) != (
                record["episodes"], record["frames"], record["fps"]
            ):
                raise ValueError("集数、帧数或 FPS 与发布清单不一致")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
        units.append(unit)
    return units


def check_schema(cur):
    cur.execute("""
        SELECT table_name, column_name, udt_name, character_maximum_length, column_default
        FROM information_schema.columns WHERE table_schema = 'public' AND
        (table_name, column_name) IN (('lerobot_episode','cam_name_list'),
                                        ('lerobot_episode','episodes_uuid_list'), ('data','dataset_type'))
    """)
    fields = {(t, c): (typ, size, default) for t, c, typ, size, default in cur}
    if (fields.get(("lerobot_episode", "cam_name_list")) != ("jsonb", None, "'[]'::jsonb")
            or fields.get(("lerobot_episode", "episodes_uuid_list")) != ("jsonb", None, "'[]'::jsonb")
            or fields.get(("data", "dataset_type"), ())[:2] != ("varchar", 64)):
        raise ValueError("生产表结构与注册脚本不符，请先运行 manage/create_tables.py")



# 仅列出注册步骤负责的列，保留各表 create_time 默认值和下游版本列。
MAPPING_COLUMNS = """lerobot_uuid, lerobot_path, dataset_name, episode_count, episodes_uuid_list,
                     lerobot_meta, top_cam_name, left_cam_name, right_cam_name, cam_name_list"""
DATA_COLUMNS = """episode_uuid, lerobot_uuid, lerobot_path, dataset_name, in_lerobot_episode_id,
                  origin_video_fps, origin_video_duration_s, origin_video_frame_count,
                  has_wrist_cam, has_body, dataset_type"""


def stage(cur, units):
    for table, columns in [("lerobot_episode", MAPPING_COLUMNS), ("data", DATA_COLUMNS)]:
        cur.execute(f"""CREATE TEMP TABLE stage_{table} ON COMMIT DROP AS
                        SELECT {columns} FROM public.{table} WITH NO DATA""")
    for unit in units:
        path = str(unit.path)
        parent = uuid5(NAMESPACE_URL, f"{DATASET}/{unit.path.name}")
        ids = [str(uuid5(parent, str(index))) for index, _, _ in unit.episodes]
        cur.execute(f"""INSERT INTO stage_lerobot_episode ({MAPPING_COLUMNS})
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (str(parent), path, DATASET, len(ids), Json(ids), Json(unit.info), HEAD,
                     unit.left, unit.right, Json(unit.cameras)))
        rows = ((ep_id, str(parent), path, DATASET, index, unit.fps, frames / unit.fps,
                 frames, wrist, unit.has_body, DATASET_TYPE)
                for ep_id, (index, frames, wrist) in zip(ids, unit.episodes))
        execute_values(cur, f"INSERT INTO stage_data ({DATA_COLUMNS}) VALUES %s", rows, page_size=1000)


def register(cur, units):
    cur.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
    cur.execute("SET LOCAL lock_timeout = '30s'")
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (DATASET,))
    check_schema(cur)
    stage(cur, units)
    cur.execute("""CREATE TEMP TABLE registered ON COMMIT DROP AS
                   SELECT lerobot_uuid FROM public.status WHERE dataset_name = %s""", (DATASET,))
    cur.execute("""SELECT s.lerobot_path FROM public.status s LEFT JOIN stage_lerobot_episode m
                   ON (s.lerobot_uuid,s.lerobot_path) = (m.lerobot_uuid,m.lerobot_path)
                   WHERE s.dataset_name = %s AND (m.lerobot_uuid IS NULL OR
                   s.download_finish IS NOT TRUE OR s.register_finish IS NOT TRUE) LIMIT 1""", (DATASET,))
    if row := cur.fetchone():
        raise ValueError(f"status 中有路径、UUID 或完成状态冲突：{row[0]}")

    # 双向核对已注册行，发现孤立、缺失或元数据变化时回滚，避免叠加统计。
    for table, columns in [("lerobot_episode", MAPPING_COLUMNS), ("data", DATA_COLUMNS)]:
        cur.execute(f"""WITH expected AS (
                            SELECT {columns} FROM stage_{table} JOIN registered USING (lerobot_uuid)
                        ), actual AS (
                            SELECT {columns} FROM public.{table} WHERE dataset_name = %s
                        )
                        SELECT lerobot_path FROM (
                            (TABLE actual EXCEPT ALL TABLE expected)
                            UNION ALL (TABLE expected EXCEPT ALL TABLE actual)
                        ) AS difference LIMIT 1""", (DATASET,))
        if row := cur.fetchone():
            raise ValueError(f"{table} 已有记录与此次注册不一致：{row[0]}")
        cur.execute(f"""INSERT INTO public.{table} ({columns})
                        SELECT {columns} FROM stage_{table} s WHERE NOT EXISTS
                        (SELECT 1 FROM registered r WHERE r.lerobot_uuid = s.lerobot_uuid)""")

    cur.execute("""INSERT INTO public.status
                   (lerobot_uuid,lerobot_path,dataset_name,download_finish,register_finish)
                   SELECT lerobot_uuid,lerobot_path,dataset_name,true,true FROM stage_lerobot_episode s
                   WHERE NOT EXISTS (SELECT 1 FROM registered r WHERE r.lerobot_uuid = s.lerobot_uuid)""")
    added = cur.rowcount
    cur.execute("""UPDATE public.status_statistic SET download_finish = download_finish + %s,
                   register_finish = register_finish + %s""", (added, added))
    if cur.rowcount != 1:
        raise ValueError("status_statistic 必须恰好有一行")
    return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="向 production_env 提交注册事务")
    args = parser.parse_args()
    units = read_release()
    counts = Counter(wrist for unit in units for _, _, wrist in unit.episodes)
    print(f"{DATASET}：{len(units)} 个 LeRobot，{sum(counts.values())} 个 episode，其中 {counts[True]} 个有腕相机。", flush=True)
    if args.apply:
        params = read_json(DBINFO)["production_env"]
        with closing(psycopg2.connect(**params, connect_timeout=5)) as conn, conn, conn.cursor() as cur:
            added = register(cur, units)
        print(f"production_env 已提交：新增 {added} 个 LeRobot，已有 {len(units) - added} 个。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, psycopg2.Error) as exc:
        sys.exit(f"注册失败：{exc}")
