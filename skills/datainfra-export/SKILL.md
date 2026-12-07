---
name: datainfra-export
description: 按条件从 DataInfra 导出 episode 的 Y 区路径 JSON 和同名 Markdown 统计报告，给入选记录追加北京时间戳。也可给已有导出版本补写报告。
---

默认库为 `production_env`，输出目录为 `/root/DataInfra/exports/`。用户可按次指定库或目录。用户明确要求导出即执行本流程；只问数量、预览或讨论条件时使用只读查询。

1. 将用户的条件翻译为针对 `public.data AS d` 的 PostgreSQL 布尔表达式。按需用仓库的 `DBInfo_readonly.json` 核对实际列名、类型和取值。字段含义、版本或条件有歧义时先确认；仅在用户明确要求全量时使用 `TRUE`。标识符按数据库实际名称引用，筛选值通过 `%s` 和 JSON 参数数组传入。已有导出历史的 episode 是否入选由本次条件决定。
2. 用项目的 Python 运行技能附带的 [导出脚本](scripts/export_episodes.py)。下面示例按数据集和腰部或底盘标记筛选；将条件替换为用户实际要求。命令中的 `$SKILL_DIR` 指本 SKILL.md 所在目录。
   ```bash
   SKILL_DIR=/root/.codex/skills/datainfra-export
   /root/DataInfra/.venv/bin/python "$SKILL_DIR/scripts/export_episodes.py" \
     --where 'd.dataset_name = %s AND d.has_body IS TRUE' \
     --params '["Lingbot-GM-100"]' \
     --criteria '仅选 Lingbot-GM-100 中 has_body 为 true 的 episode。'
   ```
   环境用 `--env test_env` 切换；自定义输出目录用 `--output`。脚本用只读连接在同一快照中筛选和解析路径，写连接只向已选中且身份匹配的 episode 追加导出历史。
3. 脚本从每个入选数据集的 `status` 最多采样 100 个 LeRobot 路径，取其父目录的公共路径。将每个入选 `data.lerobot_path` 相对此根的后缀接到该 LeRobot 自己的 `lerobot_episode.y_zone_data_root`。使用数据库路径的目录边界，保留多级后缀；Y 区目录位于另一个环境，本机无需挂载。缺少映射、Y 区根为空、路径越界或无法确定根时整批停止。零匹配仅报告数量。
4. 用 `--criteria` 简述本版筛选条件。不同数据集有不同条件时逐项写清适用范围。成功后返回同目录下的 `YYYYMMDD_HHMMSS.json` 和 `YYYYMMDD_HHMMSS.md` 链接，以及 LeRobot 数和 episode 数。JSON 每组包含 `lerobot_uuid`、`lerobot_path`、`dataset_name` 和写在同一行的升序 `episodes`。文件名中的北京时间戳追加到入选记录的 `exported_versions`。Markdown 按 `dataset_name` 汇总入选 episode 行数和 `origin_video_duration_s` 总时长，并给出合计。
5. 如提交或发布中断，在相同环境和输出目录执行 `--recover YYYYMMDD_HHMMSS`，核对导出历史并完成该次发布。

给已有版本补报告时，在相同环境和输出目录运行脚本，传入 `--report-only YYYYMMDD_HHMMSS` 和 `--criteria`。从该次请求取得原始筛选条件，有歧义时向用户确认。此模式用只读连接将原 JSON 的 episode 明细与该时间戳的历史逐条核对，再按这些记录的时长生成 Markdown。
