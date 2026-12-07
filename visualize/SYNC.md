# 黄蓝区同步

在“重置测试环境”后打开“黄蓝区同步”。蓝区备份两个运行中的 PostgreSQL 实例，黄区恢复 OBS 中最新一组完整备份。每个实例的备份独立一致。刷新页面或关闭浏览器后，任务会继续运行。

两端面板都要能执行 ICMP ping，且能访问配置的 OBS Endpoint。面板用服务端网络探测 `7.150.2.73` 和 `10.69.193.99`，任一响应即判为黄区，均未响应即判为蓝区。若无法运行探测，页面提示错误。仓库根目录的 `.env` 支持 `OBS_AK`、`OBS_SK`、`OBS_ENDPOINT`、`OBS_BUCKET`。页面可以临时覆盖 AK/SK，凭据仅在此次任务内使用。

## 蓝区

服务需要与源库主版本相同的 `pg_basebackup`、`pg_verifybackup` 和 `pg_waldump`。面板通过 `DBInfo.json` 连接两个数据库，各实例须允许面板的物理复制连接。在线复制默认限速 32 MiB/s。临时文件使用 `DB_BACKUP_WORK_DIR`，默认 `/var/tmp`。两个归档校验并上传成功后才发布完成标记。

## 黄区

恢复页通过 HTTP 代理访问 OBS。默认代理地址为 `http://szxmwg12-ga.huawei.com:8080`，可以修改。分别输入代理用户名和密码，密码中的 `@`、`:`、`%` 等字符按原样填写。浏览器可通过密码管理器保存并自动填充这两项。面板服务仅在本次恢复任务中使用代理凭据。蓝区备份直接连接 OBS。

如果之前的下载脚本使用带账号密码的 `HTTP_PROXY` 或 `HTTPS_PROXY`，在同一个 shell 启动面板即可。恢复页会显示代理地址，用户名和密码都留空即可沿用启动环境的凭据。手动填写的凭据仅用于当前操作。恢复和诊断共用 OBS SDK 的 Requests 传输（`use_http_conns=True`、`trust_env=True`）。

将完整仓库部署到 Docker 宿主机，在面板的 Python 环境安装 `visualize/requirements.txt`，按目标环境填写根目录的 `DBInfo.json`，从该环境运行 `start_visualize.sh`。面板进程需要操作本机 Docker 和目标挂载目录的权限。生产库容器为 `postgres16`，映射 `/efs-mi-east4-hpc/l00572796/BlueZoneDataPipelineDB`，测试库为 `postgres16_testenv`，映射 `/efs-mi-east4-hpc/l00572796/BludZoneDBTestEnv`。

点击“一键恢复”并确认后，面板先下载两个归档、校验 SHA-256、备份文件和 WAL，再切换容器。下载和校验期间旧库继续服务。切换完成后，面板重建连接并分别执行 SQL 健康检查，成功才清理旧数据。切换或重连失败时回退旧库。面板和任务状态页在整个过程中持续运行。

### 定位恢复等待的位置

“任务状态”显示当前步骤、本步耗时和总耗时。若停在“打开黄区存储目录并获取恢复锁”，先检查目标挂载。若停在“通过 OBS 列举”，页面会标出正在请求的页数，此时可点击“诊断 OBS 连通性”。

诊断从面板主机发起，使用表单当前的代理和 OBS 凭据。临时 AK/SK 在提交恢复后会清空，如需复测同一对临时凭据，请重新填写。诊断可在恢复前或恢复期间运行，独立于恢复任务，只读列举备份前缀下最多一个对象。结果显示实际使用的代理、CA 文件和 SDK 签名列举请求的结果。代理 407 表示代理认证失败，OBS 403 可结合错误码和 requestId 排查凭据及列举权限。网络检查总时限为 25 秒，超时时保留已完成步骤和最后等待的位置。

### 黄区出现 `unable to get local issuer certificate`

这表示面板进程无法验证通过代理收到的 HTTPS 证书链。请让黄区网络管理员确认这条链的签发机构，并提供包含受信任根 CA 和所需中间 CA 的 PEM 证书包，或由管理员补齐代理发送的中间证书。

如果之前的下载环境已经配置证书包，可以直接沿用。黄区客户端依次使用 `REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`、`SSL_CERT_FILE`，均未设置时使用 Requests 默认的 certifi 证书包。单独指定时，从仓库根目录启动面板：

```bash
REQUESTS_CA_BUNDLE=/实际路径/obs-ca-bundle.pem bash ./start_visualize.sh
```
