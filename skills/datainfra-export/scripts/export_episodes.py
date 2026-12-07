#!/usr/bin/env python3
"""Export matching DataInfra episodes and record the export timestamp."""

import argparse
import fcntl
import json
import os
import re
import sys
import time
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.extras import Json, execute_values

PROJECT = Path("/root/DataInfra")
BEIJING = ZoneInfo("Asia/Shanghai")
STAMP_FORMAT = "%Y%m%d_%H%M%S"


def db_config(path, env):
    return json.loads(path.read_text(encoding="utf-8"))[env]


def absolute(path):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise ValueError(f"需要绝对路径：{path!r}")
    result = PurePosixPath(path)
    if ".." in result.parts or result == PurePosixPath("/"):
        raise ValueError(f"无法确定目录边界：{path!r}")
    return result


def source_root(cur, dataset):
    # SYSTEM samples heap pages. Increase coverage for small/rare datasets;
    # the last query can stop at the 100th row without a random sort.
    for percent in (1, 10, 100):
        cur.execute(
            """
            SELECT lerobot_path FROM public.status TABLESAMPLE SYSTEM (%s)
            WHERE dataset_name=%s LIMIT 100
        """,
            (percent, dataset),
        )
        rows = cur.fetchall()
        if len(rows) == 100 or percent == 100:
            break
    if not rows:
        raise ValueError(f"{dataset} 在 status 中没有可采样的路径")
    root = os.path.commonpath([absolute(path).parent for (path,) in rows])
    if root == "/":
        raise ValueError(f"{dataset} 样本父目录的公共路径仅为 /")
    return PurePosixPath(root)


def selection(conn, predicate, params):
    # The only caller-supplied SQL runs on the dedicated reader connection.
    if not predicate.strip() or any(
        token in predicate for token in (";", "--", "/*", "*/")
    ):
        raise ValueError("筛选条件必须是单个 WHERE 表达式；文本值通过 --params 传入")
    episodes = []
    counts = Counter()
    seconds = Counter()
    with conn.cursor(name="export_selection") as cur:
        cur.itersize = 4000
        cur.execute(
            f"""
            SELECT d.episode_uuid,d.lerobot_uuid,d.dataset_name,d.lerobot_path,
                   d.in_lerobot_episode_id,d.origin_video_duration_s
            FROM public.data AS d WHERE ({predicate})
        """,
            params,
        )
        for episode, robot, dataset, path, index, duration in cur:
            episodes.append((episode, robot, dataset, path, index))
            counts[dataset] += 1
            seconds[dataset] += Decimal(str(duration))
    if not episodes:
        return [], [], counts, seconds

    groups = {}
    seen = set()
    for episode, robot, dataset, path, index in episodes:
        if (
            episode is None
            or episode in seen
            or robot is None
            or not dataset
            or type(index) is not int
        ):
            raise ValueError("入选 episode 的 UUID、LeRobot、数据集或集号无效或重复")
        seen.add(episode)
        key = (dataset, path)
        if robot not in groups:
            groups[robot] = (key, set())
        attrs, indices = groups[robot]
        if attrs != key or index in indices:
            raise ValueError(f"{robot} 的数据集、路径或集号冲突")
        indices.add(index)

    with conn.cursor() as cur:
        roots = {
            d: source_root(cur, d) for d in sorted({a[0] for a, _ in groups.values()})
        }
        cur.execute(
            """
            SELECT lerobot_uuid,dataset_name,lerobot_path,y_zone_data_root
            FROM public.lerobot_episode WHERE lerobot_uuid=ANY(%s::uuid[])
        """,
            (list(groups),),
        )
        locations = {}
        for robot, dataset, path, target in cur:
            if robot in locations or groups[robot][0] != (dataset, path):
                raise ValueError(f"{robot} 的映射重复，或与 data 的路径、数据集不一致")
            relative = absolute(path).relative_to(roots[dataset])
            if not relative.parts:
                raise ValueError(f"{path} 缺少 LeRobot 相对路径")
            locations[robot] = str(absolute(target) / relative)
        if locations.keys() != groups.keys():
            raise ValueError("部分入选 LeRobot 缺少 lerobot_episode 映射")

    manifest = [
        {
            "lerobot_uuid": robot,
            "lerobot_path": locations[robot],
            "dataset_name": dataset,
            "episodes": sorted(indices),
        }
        for robot, ((dataset, _), indices) in groups.items()
    ]
    manifest.sort(
        key=lambda g: (g["dataset_name"], g["lerobot_path"], g["lerobot_uuid"])
    )
    return episodes, manifest, counts, seconds


def write_report(path, stamp, criteria, counts, seconds):
    lines = [
        f"# 数据导出报告 · {stamp}",
        "",
        "## 筛选条件",
        "",
        criteria.strip(),
        "",
        "## 入选数据",
        "",
        "行数按 episode 计，时长按 `origin_video_duration_s` 求和。",
        "",
        "| dataset_name | 行数 | 总时长（秒） | 总时长（小时） |",
        "|---|---:|---:|---:|",
    ]

    def row(label, count, duration):
        return f"| {label} | {count:,} | {duration:,.2f} | {duration / 3600:,.2f} |"

    for dataset in sorted(counts):
        label = dataset.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")
        lines.append(row(label, counts[dataset], seconds[dataset]))
    lines.append(row("**合计**", sum(counts.values()), sum(seconds.values())))
    with path.open("x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())


def write_manifest(path, groups):
    def encode(value):
        return json.dumps(value, ensure_ascii=False)

    with path.open("x", encoding="utf-8") as f:
        f.write("[\n")
        for i, group in enumerate(groups):
            if i:
                f.write(",\n")
            f.write(
                "  {\n"
                + ",\n".join(f"    {encode(k)}: {encode(v)}" for k, v in group.items())
                + "\n  }"
            )
        f.write("\n]\n")
        f.flush()
        os.fsync(f.fileno())


def append_history(cur, episodes, stamp):
    # Match the same episode identities and registration fields across connections.
    cur.execute("""CREATE TEMP TABLE export_selection (
        episode uuid PRIMARY KEY, robot uuid NOT NULL, dataset text NOT NULL,
        path text NOT NULL, id integer NOT NULL
    ) ON COMMIT DROP""")
    execute_values(
        cur, "INSERT INTO export_selection VALUES %s", episodes, page_size=2000
    )
    cur.execute("ANALYZE export_selection")
    cur.execute(
        """
        UPDATE public.data d SET exported_versions =
            coalesce(d.exported_versions,'[]'::jsonb) || jsonb_build_array(%s::text)
        FROM export_selection e
        WHERE (d.episode_uuid,d.lerobot_uuid,d.dataset_name,d.lerobot_path,d.in_lerobot_episode_id)
            = (e.episode,e.robot,e.dataset,e.path,e.id)
          AND (d.exported_versions IS NULL OR jsonb_typeof(d.exported_versions)='array')
          AND NOT (coalesce(d.exported_versions,'[]'::jsonb) @> %s::jsonb)
        RETURNING d.episode_uuid
    """,
        (stamp, Json([stamp])),
    )
    if cur.rowcount != len(episodes) or {r[0] for r in cur} != {r[0] for r in episodes}:
        raise ValueError("入选记录已变化、重复或导出历史格式异常，整次回滚")


@contextmanager
def output_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def pending_path(directory, env, stamp):
    return directory / f".{env}.{stamp}.pending"


def next_stamp(cur, directory):
    while True:
        stamp = datetime.now(BEIJING).strftime(STAMP_FORMAT)
        if not any(
            (directory / f"{stamp}.{ext}").exists() for ext in ("json", "md")
        ) and not list(directory.glob(f".*.{stamp}.pending")):
            cur.execute(
                "SELECT EXISTS (SELECT FROM public.data WHERE exported_versions @> %s::jsonb)",
                (Json([stamp]),),
            )
            if not cur.fetchone()[0]:
                return stamp
        time.sleep(0.2)


def publish(staged, final, fd):
    try:
        os.link(staged, final)
    except FileExistsError:
        if not staged.samefile(final):
            raise ValueError(f"已有不同的导出文件：{final}")
    os.fsync(fd)
    staged.unlink()
    os.fsync(fd)


def validate_stamp(stamp):
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}", stamp):
        raise ValueError("版本参数必须是 YYYYMMDD_HHMMSS")


def manifest_rows(groups):
    return sorted(
        (g["dataset_name"], g["lerobot_uuid"], i) for g in groups for i in g["episodes"]
    )


def backfill_report(reader, directory, stamp, criteria, fd):
    validate_stamp(stamp)
    manifest = directory / f"{stamp}.json"
    report = manifest.with_suffix(".md")
    if report.exists():
        raise ValueError(f"报告已存在：{report}")
    expected = manifest_rows(json.loads(manifest.read_text(encoding="utf-8")))
    counts = Counter()
    seconds = Counter()
    actual = []
    with reader.cursor(name="export_history") as cur:
        cur.execute(
            """SELECT dataset_name,lerobot_uuid,in_lerobot_episode_id,origin_video_duration_s
               FROM public.data WHERE exported_versions @> %s::jsonb""",
            (Json([stamp]),),
        )
        for dataset, robot, index, duration in cur:
            actual.append((dataset, robot, index))
            counts[dataset] += 1
            seconds[dataset] += Decimal(str(duration))
    if not expected or sorted(actual) != expected:
        raise ValueError("JSON 清单与该版本的数据库导出历史不一致，无法补写报告")
    with TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / report.name
        write_report(staged, stamp, criteria, counts, seconds)
        publish(staged, report, fd)
    print(f"已补写 {report}，共 {len(actual)} 个 episode。")


def recover(reader, directory, env, stamp, fd):
    validate_stamp(stamp)
    staged = pending_path(directory, env, stamp)
    staged_report = staged.with_suffix(".pending.md")
    final = directory / f"{stamp}.json"
    if not staged.exists():
        raise ValueError(f"没有待恢复导出：{staged}")
    with reader.cursor() as cur:
        cur.execute(
            """
            SELECT dataset_name,lerobot_uuid,in_lerobot_episode_id FROM public.data
            WHERE exported_versions @> %s::jsonb
        """,
            (Json([stamp]),),
        )
        actual = sorted(cur)
    if not actual and not final.exists():
        staged_report.unlink(missing_ok=True)
        staged.unlink()
        os.fsync(fd)
        print("库中没有该时间戳，已清理未提交的暂存文件。")
        return
    groups = json.loads(staged.read_text(encoding="utf-8"))
    expected = manifest_rows(groups)
    if not actual or expected != actual:
        raise ValueError("待恢复清单与导出历史不一致，保留暂存文件供核对")
    if staged_report.exists():
        publish(staged_report, final.with_suffix(".md"), fd)
    publish(staged, final, fd)
    print(f"已恢复 {final}，共 {len(actual)} 个 episode。")


def run(args):
    read = db_config(args.project / "DBInfo_readonly.json", args.env)
    if args.report_only:
        with (
            output_lock(args.output) as fd,
            closing(psycopg2.connect(**read)) as reader,
        ):
            reader.set_session(readonly=True, isolation_level="REPEATABLE READ")
            backfill_report(reader, args.output, args.report_only, args.criteria, fd)
        return
    write = db_config(args.project / "DBInfo.json", args.env)
    if (
        any(str(read[k]) != str(write[k]) for k in ("host", "port", "dbname"))
        or read["user"] == write["user"]
    ):
        raise ValueError("读写配置必须指向同一环境，且使用独立只读账号")
    with (
        output_lock(args.output) as fd,
        closing(psycopg2.connect(**write)) as writer,
        closing(psycopg2.connect(**read)) as reader,
        writer.cursor() as cur,
    ):
        # Serialize exports across output directories as well, including the read
        # snapshot for filters such as "never exported". Released on disconnect.
        cur.execute("SELECT pg_advisory_lock(5432, 20261204)")
        reader.set_session(readonly=True, isolation_level="REPEATABLE READ")
        if args.recover:
            recover(reader, args.output, args.env, args.recover, fd)
            return
        pending = next(args.output.glob(f".{args.env}.*.pending"), None)
        if pending:
            raise ValueError(
                f"先恢复未结束的导出：--recover {pending.name.split('.')[2]}"
            )
        with reader:
            episodes, manifest, counts, seconds = selection(
                reader, args.where, args.params
            )
            if not episodes:
                print("匹配 0 个 episode，本次未导出。")
                return
            with reader.cursor() as rc:
                stamp = next_stamp(rc, args.output)
                criteria = args.criteria or (
                    "```sql\n"
                    + rc.mogrify(args.where, args.params).decode("utf-8")
                    + "\n```"
                )
        staged = pending_path(args.output, args.env, stamp)
        staged_report = staged.with_suffix(".pending.md")
        final = args.output / f"{stamp}.json"
        try:
            write_manifest(staged, manifest)
            write_report(staged_report, stamp, criteria, counts, seconds)
            os.fsync(fd)
            append_history(cur, episodes, stamp)
        except BaseException:
            writer.rollback()
            staged_report.unlink(missing_ok=True)
            staged.unlink(missing_ok=True)
            raise
        # A failed COMMIT acknowledgement has an ambiguous outcome. Keep the
        # staged bytes until --recover can check the timestamp via the reader.
        try:
            writer.commit()
            publish(staged_report, final.with_suffix(".md"), fd)
            publish(staged, final, fd)
        except BaseException:
            print(
                f"请在同一环境和输出目录运行 --recover {stamp} 核对提交状态。",
                file=sys.stderr,
            )
            raise
        print(
            f"{final} 和 {final.with_suffix('.md')}，{len(manifest)} 个 LeRobot，{len(episodes)} 个 episode。"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env", choices=["production_env", "test_env"], default="production_env"
    )
    parser.add_argument(
        "--project", type=Path, default=PROJECT, help="包含两份 DBInfo 配置的目录"
    )
    parser.add_argument("--output", type=Path, default=PROJECT / "exports")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--where", help="基于 public.data 别名 d 的参数化 WHERE 表达式")
    mode.add_argument("--recover", help="核对历史并恢复已经暂存的导出")
    mode.add_argument(
        "--report-only", help="按现有 JSON 和导出历史补写指定时间戳的报告"
    )
    parser.add_argument(
        "--criteria", help="报告采用的简短筛选条件，可用多行描述不同数据集"
    )
    parser.add_argument(
        "--params", type=json.loads, default=[], help="按占位符顺序给出 JSON 数组"
    )
    args = parser.parse_args()
    if not isinstance(args.params, list):
        parser.error("--params 必须是 JSON 数组")
    if args.report_only and not (args.criteria or "").strip():
        parser.error("补报告时请用 --criteria 提供该版本原始筛选条件")
    try:
        run(args)
    except (OSError, ValueError, KeyError, psycopg2.Error) as exc:
        parser.exit(1, f"导出失败：{exc}\n")


if __name__ == "__main__":
    main()
