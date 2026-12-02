#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["psycopg2-binary>=2.9,<3", "pyarrow>=12"]
# ///
"""按发布清单注册 Lingbot-GM-100。默认校验文件，指定 --env 和 --apply 才写库。

例如：uv run register/register_lingbot.py --unit AgileX__BM-074 --env test_env --apply
可重复传 --unit 或使用 --all；重复注册会核对已有记录。
"""

import argparse
import math
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import psycopg2
import pyarrow.parquet as pq
from psycopg2.extras import Json, execute_values
from register_robocoin import (
    DATA_COLUMNS,
    DBINFO,
    HEAD,
    LEFT,
    MAPPING_COLUMNS,
    RIGHT,
    read_json,
)

ROOT = Path("/mnt/sfs_turbo/public/datasets/lingbot-gm-100/standard_v3")
DATASET = "Lingbot-GM-100"
RELEASE = ROOT.parent / "control/handoff-v1/release/database/registration-roots.json"
COLUMNS = {
    "lerobot_episode": MAPPING_COLUMNS,
    "data": DATA_COLUMNS + ", origin_task_desc",
}


@dataclass
class Unit:
    path: Path
    info: dict
    cameras: list[str]
    body: bool
    # episode_index -> (length, tasks[0], has_wrist_cam)
    episodes: dict[int, tuple[int, str, bool]]


def read_unit(record):
    path = Path(record["lerobot_path"])
    info = read_json(path / "meta/info.json")
    source = read_json(path / "meta/source.json")
    if (
        info["codebase_version"] != "v3.0"
        or source["revision"] != record["revision"]
        or source["key"] != record["source"]
    ):
        raise ValueError("版本或来源与发布清单不一致")
    features = info["features"]
    cameras = sorted(p.name for p in (path / "videos").iterdir() if p.is_dir())
    video_keys = {k for k, v in features.items() if v["dtype"] == "video"}
    if (
        set(cameras) != video_keys
        or HEAD not in cameras
        or video_keys - {HEAD, LEFT, RIGHT}
    ):
        raise ValueError(f"相机字段与目录不匹配或角色待确认：{cameras}")
    fps = info["fps"]
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("相机帧率无效或不一致")
    for k in cameras:
        rates = [
            features[k][field]["video.fps"]
            for field in ("info", "video_info")
            if "video.fps" in features[k].get(field, {})
        ]
        if any(rate != fps for rate in rates):
            raise ValueError(f"{k} 的相机帧率与子库帧率不一致")
    body = any(
        k.startswith("source.observation.state.")
        and k.split(".")[3] in {"waist", "base", "mobile", "chassis", "torso"}
        for k in features
    )
    task_names = set(
        pq.read_table(path / "meta/tasks.parquet", columns=["task"])
        .column(0)
        .to_pylist()
    )
    columns = [
        "episode_index",
        "length",
        "tasks",
        "data/chunk_index",
        "data/file_index",
    ]
    columns += [
        f"videos/{k}/{field}"
        for k in cameras
        for field in ("chunk_index", "file_index", "from_timestamp", "to_timestamp")
    ]
    episodes = {}
    media = set()
    for shard in sorted((path / "meta/episodes").glob("chunk-*/file-*.parquet")):
        for row in pq.read_table(shard, columns=columns).to_pylist():
            i, frames, tasks = row["episode_index"], row["length"], row["tasks"]
            if (
                type(i) is not int
                or i < 0
                or i in episodes
                or type(frames) is not int
                or frames <= 0
            ):
                raise ValueError(f"episode_index 或 length 无效：{i}, {frames}")
            if not (
                isinstance(tasks, list)
                and len(tasks) == 1
                and isinstance(tasks[0], str)
                and tasks[0].strip()
                and tasks[0] in task_names
            ):
                raise ValueError(f"episode {i} 的原始任务描述需要核对：{tasks!r}")
            media.add(
                info["data_path"].format(
                    chunk_index=row["data/chunk_index"],
                    file_index=row["data/file_index"],
                )
            )
            views = set()
            for k in cameras:
                prefix = f"videos/{k}/"
                chunk, file, start, end = (
                    row[prefix + s]
                    for s in (
                        "chunk_index",
                        "file_index",
                        "from_timestamp",
                        "to_timestamp",
                    )
                )
                if (chunk, file, start, end) == (None, None, None, None):
                    continue
                if None in (chunk, file, start, end) or not math.isclose(
                    (end - start) * fps, frames, abs_tol=0.05
                ):
                    raise ValueError(f"episode {i} 的 {k} 视频区间与原始帧数不一致")
                video_path = info["video_path"].format(
                    video_key=k, chunk_index=chunk, file_index=file
                )
                media.add(video_path)
                views.add(k)
            if HEAD not in views:
                raise ValueError(f"episode {i} 缺少头部视角")
            episodes[i] = (frames, tasks[0], bool(views & {LEFT, RIGHT}))
    if (
        sorted(episodes) != sorted(record["episode_indices"])
        or not episodes
        or len(episodes) != info["total_episodes"]
        or sum(v[0] for v in episodes.values()) != info["total_frames"]
    ):
        raise ValueError("episode 集号、集数或总帧数与发布元数据不一致")
    for relative in media:
        if not (path / relative).is_file():
            raise ValueError(f"缺少文件 {relative}")
    return Unit(path, info, cameras, body, episodes)


def stage(cur, units):
    for table, cols in COLUMNS.items():
        cur.execute(
            f"CREATE TEMP TABLE stage_{table} ON COMMIT DROP AS SELECT {cols} FROM public.{table} WITH NO DATA"
        )
    for u in units:
        parent = uuid5(NAMESPACE_URL, f"{DATASET}/{u.path.name}")
        ids = {i: str(uuid5(parent, str(i))) for i in sorted(u.episodes)}
        cur.execute(
            f"""INSERT INTO stage_lerobot_episode ({MAPPING_COLUMNS})
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(parent),
                str(u.path),
                DATASET,
                len(ids),
                Json(list(ids.values())),
                Json(u.info),
                HEAD,
                LEFT if LEFT in u.cameras else None,
                RIGHT if RIGHT in u.cameras else None,
                Json(u.cameras),
            ),
        )
        fps = u.info["fps"]
        rows = [
            (
                ids[i],
                str(parent),
                str(u.path),
                DATASET,
                i,
                fps,
                frames / fps,
                frames,
                wrist,
                u.body,
                "真机",
                task,
            )
            for i, (frames, task, wrist) in u.episodes.items()
        ]
        execute_values(
            cur,
            f"INSERT INTO stage_data ({COLUMNS['data']}) VALUES %s",
            rows,
            page_size=1000,
        )


def register(cur, units):
    stage(cur, units)
    cur.execute("SET LOCAL lock_timeout = '30s'")
    # 测试库重置后可能没有唯一索引，串行核对和写入，防止重名或重复计数。
    cur.execute(
        "LOCK TABLE public.status, public.lerobot_episode, public.data, public.status_statistic IN SHARE ROW EXCLUSIVE MODE"
    )
    selected = """lerobot_uuid IN (SELECT lerobot_uuid FROM stage_lerobot_episode)
                  OR lerobot_path IN (SELECT lerobot_path FROM stage_lerobot_episode)"""
    cur.execute(f"""CREATE TEMP TABLE registered ON COMMIT DROP AS
                    SELECT * FROM public.status WHERE {selected}""")
    cur.execute("""SELECT r.lerobot_path FROM registered r LEFT JOIN stage_lerobot_episode s
                   USING (lerobot_uuid,lerobot_path,dataset_name)
                   GROUP BY r.lerobot_path HAVING count(*) <> 1 OR count(s.lerobot_uuid) <> 1
                   OR NOT bool_and(r.download_finish IS TRUE AND r.register_finish IS TRUE) LIMIT 1""")
    if row := cur.fetchone():
        raise ValueError(f"已有 status 记录冲突：{row[0]}")
    for table, cols in COLUMNS.items():
        # 只比对此次选择的 LeRobot，允许先试注册再追加其他子库。
        where = selected
        if table == "data":
            where += " OR episode_uuid IN (SELECT episode_uuid FROM stage_data)"
        cur.execute(f"""WITH actual AS (SELECT {cols} FROM public.{table} WHERE {where}),
                        expected AS (SELECT {cols} FROM stage_{table}
                                     WHERE lerobot_uuid IN (SELECT lerobot_uuid FROM registered))
                        SELECT lerobot_path FROM (
                          (TABLE actual EXCEPT ALL TABLE expected)
                          UNION ALL (TABLE expected EXCEPT ALL TABLE actual)
                        ) AS diff LIMIT 1""")
        if row := cur.fetchone():
            raise ValueError(f"已有 {table} 与磁盘数据不一致：{row[0]}")
        cur.execute(f"""INSERT INTO public.{table} ({cols}) SELECT {cols} FROM stage_{table}
                        WHERE lerobot_uuid NOT IN (SELECT lerobot_uuid FROM registered)""")
    cur.execute("""INSERT INTO public.status (lerobot_uuid,lerobot_path,dataset_name,download_finish,register_finish)
                   SELECT lerobot_uuid,lerobot_path,dataset_name,true,true FROM stage_lerobot_episode
                   WHERE lerobot_uuid NOT IN (SELECT lerobot_uuid FROM registered)""")
    added = cur.rowcount
    cur.execute(
        """UPDATE public.status_statistic SET download_finish=download_finish+%s,
                   register_finish=register_finish+%s""",
        (added, added),
    )
    if cur.rowcount != 1:
        raise ValueError("status_statistic 应恰有一行")
    return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subset = parser.add_mutually_exclusive_group(required=True)
    subset.add_argument("--unit", action="append", help="指定一个完整子目录名，可重复")
    subset.add_argument("--all", action="store_true", help="发布清单上的全部子库")
    parser.add_argument("--env", choices=("test_env", "production_env"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not args.env:
        parser.error("--apply 需显式指定 --env")
    entries = read_json(RELEASE)
    records = {Path(e["lerobot_path"]).name: e for e in entries}
    if len(records) != len(entries) or any(
        Path(e["lerobot_path"]).parent != ROOT for e in entries
    ):
        raise ValueError("发布清单存在路径冲突或不属于指定根目录")
    names = sorted(records) if args.all else args.unit
    if set(names) - records.keys() or len(names) != len(set(names)):
        raise ValueError("指定的子库名重复或未在发布清单中找到")
    units = []
    for name in names:
        try:
            units.append(read_unit(records[name]))
        except (ValueError, KeyError, OSError, TypeError) as exc:
            raise ValueError(f"{name}：{exc}") from exc
    print(
        f"已校验 {len(units)} 个 LeRobot、{sum(len(u.episodes) for u in units)} 个 episode。"
    )
    if args.apply:
        with (
            closing(
                psycopg2.connect(**read_json(DBINFO)[args.env], connect_timeout=5)
            ) as conn,
            conn,
            conn.cursor() as cur,
        ):
            added = register(cur, units)
        print(
            f"{args.env} 注册完成：新增 {added} 个 LeRobot，已有 {len(units) - added} 个。"
        )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, psycopg2.Error) as exc:
        sys.exit(f"注册失败：{exc}")
