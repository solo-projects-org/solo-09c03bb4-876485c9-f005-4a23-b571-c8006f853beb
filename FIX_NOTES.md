# 水务月报核对 —— 内存与出表修复说明（FIX_NOTES）

日期：2026-12-07　分支：main（工作区修复，未提交 git）

## 1. 问题

两版水务月报各有十多万明细格；当多个合计项各自漏掉十多万条明细时，旧实现
（`app/core/compare.py`）为每个合计项构造完整的新旧键集合，并用 `sorted(差集)`
把**全量漏计/多计键列表**挂在 `ItemResult` 上、随报告一直留在内存，
`report.py` 再从这些列表写 CSV；网页渲染与下载链路都以这些全量列表为数据源。
差异总量随“合计项数 × 每项差异数”线性增长，大文件 + 多项大差异时可能耗尽内存，
Flask/gunicorn 无法完成请求、结果页和报告出不来。

任务要求的目标形态：两份明细索引与各项状态/计数/前 200 预览可留内存；
处理引用键和差异时只保留当前批次；换位后仍按 `(水厂号, 月份, 指标)` 比较、
空值照计；重复键的全局判定不受重复坐标是否在引用范围内影响；页面每项每类
前 200；两份 CSV 保留原列与行序结构、含全部差异；概要/页面/CSV 计数一致；
写出失败要说明原因，两份 CSV 都写完才开放下载；保留 Docker Compose 与可试用网页。

## 2. 修复内容

### `app/core/compare.py`（重写核对引擎，公开 API 保持兼容）

- 新增 `KeySpace`：合并两版 `KeyIndex` 的规范键为统一 gid 空间（键元组复用
  索引内已有对象，不复制字符串）。两版索引仍按原方式常驻内存。
- 每个合计项的引用矩形仍经 `iter_batches(..., 20000)` **分批**展开坐标，
  但只把触及的 gid 标记到两张紧凑 `bytearray` 位图（每 gid 1 字节，逐项创建、
  项结束即释放）；批次坐标列表用完即弃，不再构造整项键集合。
- 差异扫描分两遍（先漏计块、后多计块），逐键：
  - 累加 `missing_count` / `extra_count`（全量精确计数）；
  - 只保留前 `MAX_WEB_KEYS = 200` 个键到 `ItemResult.missing_keys/extra_keys`
    （小结果集时即为全量，旧测试的等值断言不受影响）；
  - 通过可选 `DiffSink.write_diff(number, kind, key)` 回调把**每个**差异键
    即时交给 CSV 写入器。
- 状态判定顺序与规则不变（有 review 原因即待复核；否则按漏/多计数判
  漏计/多计/漏计+多计/一致；缺项照旧）。
- **重复键语义加固**：待复核判定直接用两版索引的全局 `duplicate_keys` 集合，
  对“引用矩形触及的每个规范键”做成员判断。因此某键在该版明细中存在重复时，
  只要引用范围碰到其中一处，即使另一处重复坐标在引用范围外，该合计项仍判
  待复核（原因文案补充了这一说明）。新增新旧两版各一个回归测试。
- `keys_for_web()` 改为返回预览列表 + 基于全量计数的 `missing_total/extra_total`
  与截断标志；保留 `missing/extra/missing_truncated/extra_truncated` 键。
- 保留旧的 `collect_range_keys()`（集合版工具函数）供小范围调用/兼容。

### `app/core/report.py`

- 表头与列顺序**原样保留**：
  概要 `合计项编号,状态,旧版引用格数,新版引用格数,漏计数量,多计数量,待复核原因,旧版公式,新版公式`；
  明细 `合计项编号,差异类型,水厂号,月份,指标`（`utf-8-sig`）。
- 新增流式接收器 `KeyDetailCsvSink`：实现 `DiffSink` 协议，边核对边写全量
  明细行，每 2 万行 flush，支持 `with`；内存中只有 csv/文件缓冲。
- `write_summary_csv()` 改用 `ItemResult.missing_count/extra_count`
  （带 `len(...)` 兜底），保证与页面、明细行数同源一致。
- 保留 `write_key_details_csv(path, report)` 兼容入口（写报告已持有的键列表；
  全量大导出走 sink / pipeline）。
- 导出文件名常量 `SUMMARY_FILENAME` / `KEYS_FILENAME` 供 web/pipeline 共用。

### `app/core/pipeline.py`（新增，上传后核对+出表统一流水线）

- `run_check(old_path, new_path, out_dir, ...)`：加载两份 bundle（解析异常原样
  抛出，由网页提示“核对失败”）→ `publish_reports()`。
- `publish_reports()`：在目标目录写**临时文件** `.<正式名>.tmp-<hex>`，
  用 `KeyDetailCsvSink` 流式核对写明细 CSV，再写概要 CSV，逐个 `fsync`，
  最后 `os.replace` 原子发布两个正式文件名；成功后返回报告与路径/差异行数。
- 任一 `OSError`（磁盘满、权限、目录不存在等）：关闭 sink、清理临时文件，
  抛 `ReportWriteError`，消息含异常类型与原因及处置建议；其他异常也清理临时文件
  后原样抛出。

### `app/web.py`

- `/compare` 改调 `run_check()`；`ReportWriteError` 单独捕获，flash
  “报告 CSV 写出失败：……原因……”并 302 回上传页（记 exception 日志）；
  其余解析/核对异常仍 flash“核对失败：……”。只有成功才渲染结果页（下载链接
  此时才出现）。
- 下载路由：文件名白名单不变；新增**两份 CSV 同时存在**的门禁，缺一即 404；
  `job_id` 经 `secure_filename` 校验，杜绝路径穿越。
- 新增 413（超过 200MB）处理器，回到上传页并给出中文说明。
- `create_app(instance_path=None)` 增加可选实例目录参数（默认行为不变，
  便于测试隔离）。

### `app/templates/result.html`

- 每个差异类别显示“共 **N** 个漏计/多计键，页面列前 M 个”，N 取全量计数
  （与概要 CSV 的“漏计数量/多计数量”同一字段），截断提示改为
  “仅展示前 200 条，全部 N 条见 CSV”；预览列表仍由 `keys_for_web` 限 200。
- 下载区新增一行：明细 CSV 差异总行数，并说明与各项计数之和一致。

### `cli_compare.py`

- 带 `--out-dir` 时走 `publish_reports()` 流式流水线（全量 CSV、原子发布、
  失败打印原因并以退出码 2 返回）；不带目录时仍只核对并打印前 200 预览。
- 逐项输出改为全量计数 + 预览，截断提示使用真实总数。

### `tests/test_streaming_fix.py`（新增 10 个测试）

覆盖：重复键另一副本在引用范围外仍待复核（旧版/新版各一）；引擎 200 预览
上限与全量计数；Flask 上传后页面恰好 200 个 `<li>`、计数文案正确、CSV 259 行
全量且含预览外尾键；漏计/多计各 300 时两类各截 200、页面 400 个 `<li>`、
CSV 两类集合精确；sink 写失败时页面 flash 原因且无正式/临时 CSV 发布；
 companion CSV 缺失时下载 404；输出目录创建失败包装为 `ReportWriteError`；
CLI 流式写出全量且空值键照计；**14.4 万格/版、5 项、451,197 条差异的
大规模端到端回归**（计数、预览上限、CSV 行数=计数和、临时文件清理）。

### 文档/环境

- `README.md` 更新核对规则、目录结构（新增 pipeline、测试 36 个）、
  内存模型与实测数据、CSV 行序说明。
- 本沙箱系统 Python 无 pip，按项目既有 `vendor/` 机制用 get-pip +
  `pip install --target=/workspace/vendor` 安装了 requirements 锁定版本
  （flask 3.1.3 / openpyxl 3.1.5 / gunicorn 23.0.0）与 pytest 8.3.4；
  `vendor/` 已在 `.gitignore` 与 `.dockerignore` 中，容器构建仍走
  `requirements.txt`，不受影响。

## 3. 自测结果（均在本环境实际执行）

1. **全量测试**：`python3 run_tests.py -q` → `36 passed`
   （原 26 个全部保持通过 + 新增 10 个），约 8–21 秒（含大规模用例）。
2. **修复前基线复现**：用独立脚本生成 P=2000 水厂 × 12 月 × 6 指标的
   plant_rows 旧版与行列换位 metric_rows 新版（各 144,000 明细格；
   5 个合计项：项1 全量对全量=一致，项2–4 旧引用 108,000/120,000/122,400 键、
   新只引 1 格，项5 旧 144,000 vs 新 43,200），旧代码全程持有
   **451,197** 条差异列表引用，峰值 RSS 约 224 MiB，4.9 秒，CSV 451,198 行
   （含表头）。
3. **修复后同一夹具**：
   - 流水线校验脚本：5 项计数
     `144000→144000 一致`、漏 `107,999 / 119,999 / 122,399 / 100,800`，
     与基线**逐项计数完全一致**；明细 CSV 451,197 行、类型分布全为漏计；
     每项内存预览恰好 200/200；无临时文件残留；`VERIFY PASS`。
   - 与旧代码产出的明细 CSV 按行集合比对：HTTP 下载版、CLI 版、流水线版
     三份均与基线**行集合完全相等**（`True`），概要核心列逐行相等；
     差异仅为类内行序（旧=字典序，新=扫描序），列、表头、项序、漏计先于多计
     的结构不变。
   - 精简内存测量：新路径全程仅持有 **800** 条预览条目（旧路径 451,197），
     峰值 RSS 约 226 MiB、5.1 秒；在 `ulimit -v 300000/393216/524288 KB`
     三档虚拟内存限制下新旧路径均完成（该规模下瓶颈是 openpyxl 全量加载与
     两版索引，非差异列表；新设计消除的是差异保留随“项数×差异数”线性增长的
     内存项）。
4. **更大压力**：P=5000（两版各 360,000 格，847,197 条差异）：
   新流水线 12.6 秒完成、峰值 RSS 约 642 MiB、预览仍为每项 200；
   旧代码同夹具 12.2 秒、644 MiB、持有 847,197 条列表——规模越大，
   新路径的保留状态优势越明显，且差异落盘不占报告内存。
5. **真实 HTTP 网页**（gunicorn，先用 1 worker 再用 Dockerfile 原参数
   `--workers 2 --threads 2 --timeout 300 --max-requests 50 ...` 各起一次）：
   - `GET /` 200，含“开始核对”；
   - 144k 夹具 `POST /compare` → 200 结果页（5.7 秒），页面计数
     107999/119999/122399/100800 正确，`<li>` 恰好 800（4 项 × 200）；
     经 HTTP 下载两份 CSV：概要 6 行内容正确，明细 14,438,361 字节、
     451,198 行；请求结束后 worker RSS 约 166 MiB；
   - 随仓库样例 `old_report.xlsx + new_transposed_missing.xlsx` 网页上传：
     四个状态徽章齐全（漏计 / 漏计+多计 / 待复核 / 新版缺项），
     空值漏计键 `W002 / 2026-01 / 供水量`、项2 的 `W001 / 2026-02 / 售水量`、
     多参数公式待复核原因、缺项原因均在页面；下载的概要与修复前归档的
      golden CSV 内容一致；
   - `old_report.xlsx + new_transposed_ok.xlsx` → 4 项全部“一致”，
     概览 `4 一致`；
   - 错误路径：非 `.xlsx` → 302 回首页并 flash“仅支持 .xlsx 格式文件”；
     伪装成 xlsx 的文本 → 302 且带 cookie 跟随可见
     “核对失败：File is not a zip file”，gunicorn 日志记录 traceback；
     未知 job 下载、路径穿越片段均 404。
6. **Docker/启动相关静态验证**：`docker-compose.yml` 通过 YAML 解析
   （services.web / volumes.app_instance 结构不变）；`python -m compileall`
   全部源码通过；`samples/make_samples.py` 重新生成三份样例成功；
   用 `vendor/` 中与 requirements 同版本的 gunicorn 按 Dockerfile 的
   完整 CMD（2 worker、2 thread、timeout 300、max-requests 50/jitter 10）
   启动 `wsgi:app`，master+2 worker 正常，Compose healthcheck 的
   `urllib.request.urlopen('http://127.0.0.1:8000/')` 成功，上传核对 200。
7. 测试产生的临时 instance 作业目录已清理，`instance/` 恢复为仓库原有
   10 个归档作业；gunicorn 试验进程已全部停止；压测脚本与数据在
   `/tmp/waterfix/`（仓库外），未污染工作区。

复现命令（本环境）：

```bash
python3 run_tests.py -q                                   # 36 passed
PYTHONPATH=/workspace/vendor python3 /workspace/wsgi.py   # 本地网页 http://localhost:8000
python3 -I /workspace/cli_compare.py \
  /tmp/waterfix/data/old_big.xlsx /tmp/waterfix/data/new_big.xlsx \
  --out-dir /tmp/waterfix/run/cli_out
```

## 4. 未完成项 / 限制

- 本沙箱**没有 docker CLI / daemon**（`command -v docker` 为空），因此未实际执行
  `docker compose up --build`；已做的替代验证：compose YAML 合法、Dockerfile
  与 compose 文件本次未改、新模块位于 `app/` 内会被现有 `COPY app ./app` 带入、
  并用锁定版本 gunicorn 以 Dockerfile 原启动参数在本机成功启动并通过健康检查与
  上传。建议在有 Docker 的环境执行一次 `docker compose up --build` 做最终确认。
- 沙箱系统 Python 无 pip，测试依赖装在 `/workspace/vendor/`（项目本就支持的
  兜底路径，且被 `.gitignore`/`.dockerignore` 排除）；评审/CI 若用
  `pip install -r requirements.txt` 或 `python3 run_tests.py`（会自动加入
  vendor）均可。
- CSV 类内行序由旧版的“元组字典序”改为“核对扫描顺序（gid/坐标批次顺序）”；
  列、表头、合计项顺序、每项漏计块先于多计块均保持不变，差异键集合与计数与
  旧版逐行集合相等。若业务方强依赖字典序行序，需要额外的外部排序/落盘排序，
  与“差异处理只保留当前批次”的内存目标冲突，需另行权衡。
- 内存大头仍是 openpyxl 非只读加载两份工作簿的单元格对象与三份坐标字典
  （36 万格双版峰值约 642 MiB）；按任务要求明细索引保留内存，未改只读加载，
  以免影响合并单元格/随机取格的表头解析兼容性。
- 未执行 git commit（用户未要求）；当前修复全部在工作区文件中，git 索引维持
  会话开始时的状态。
