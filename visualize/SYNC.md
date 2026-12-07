# 黄蓝区同步

在“重置测试环境”后打开“黄蓝区同步”。蓝区备份两个运行中的 PostgreSQL 实例，黄区恢复 OBS 中最新一组完整备份。每个实例的备份独立一致。刷新页面或关闭浏览器后，任务会继续运行。

两端面板都要能执行 ICMP ping，且能访问配置的 OBS Endpoint。面板用服务端网络探测 `7.150.2.73` 和 `10.69.193.99`，任一响应即判为黄区，均未响应即判为蓝区。若无法运行探测，页面提示错误。仓库根目录的 `.env` 支持 `OBS_AK`、`OBS_SK`、`OBS_ENDPOINT`、`OBS_BUCKET`。页面可以临时覆盖 AK/SK，凭据仅在此次任务内使用。

## 蓝区

服务需要与源库主版本相同的 `pg_basebackup`、`pg_verifybackup` 和 `pg_waldump`。面板通过 `DBInfo.json` 连接两个数据库，各实例须允许面板的物理复制连接。在线复制默认限速 32 MiB/s。临时文件使用 `DB_BACKUP_WORK_DIR`，默认 `/var/tmp`。两个归档校验并上传成功后才发布完成标记。

## 黄区

将完整仓库部署到 Docker 宿主机，在面板的 Python 环境安装 `visualize/requirements.txt`，按目标环境填写根目录的 `DBInfo.json`，从该环境运行 `start_visualize.sh`。面板进程需要操作本机 Docker 和目标挂载目录的权限。生产库容器为 `postgres16`，映射 `/efs-mi-east4-hpc/l00572796/BlueZoneDataPipelineDB`，测试库为 `postgres16_testenv`，映射 `/efs-mi-east4-hpc/l00572796/BludZoneDBTestEnv`。

点击“一键恢复”并确认后，面板先下载两个归档、校验 SHA-256、备份文件和 WAL，再切换容器。下载和校验期间旧库继续服务。切换完成后，面板重建连接并分别执行 SQL 健康检查，成功才清理旧数据。切换或重连失败时回退旧库。面板和任务状态页在整个过程中持续运行。
