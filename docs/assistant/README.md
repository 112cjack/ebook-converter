# 书渡 · 助手对接说明（后端接口交接）

> 面向「本地电脑助手」开发者的简短交接。完整机器可读契约见同目录 `openapi.json`。
> 本项目另一 AI 会话负责前端（`webapp/static/`）；后端契约问题只找后端会话。

## 一、发现运行中的实例（关键）

端口从 7788 起动态递增（最多试 20 个），**不要假设固定 7788**。可靠发现流程：

1. 读状态文件 `%LOCALAPPDATA%\shudu\instance.json`（Windows）：
   ```json
   { "app": "书渡", "pid": 12345, "port": 7788, "url": "http://127.0.0.1:7788",
     "started_at": 1797852115, "mode": "source", "server": "waitress", "base_dir": "..." }
   ```
2. 文件存在 → TCP 探测 `url` 可达 → 直接用该 URL，**不要另启进程**（重复启动会落到别的端口，还会弹出第二个窗口打扰用户）。
3. 文件不存在或连不上 → 程序未运行。启动方式（二选一）：
   - 打包版：用户桌面快捷方式，或 `dist\书渡.exe`（工作目录=exe 所在目录）
   - 源码版：项目根 `python run_webapp.py`（工作目录=项目根）
   等状态文件出现且端口可达后再调用接口。
4. 状态文件由程序退出时自动清空；若程序被强杀残留了文件，以「文件存在但端口连不上」判定为未运行（见第 2 步），可安全忽略残留并覆盖。

非敏感说明：状态文件只含 pid/端口/启动时间/模式，无路径隐私顾虑（base_dir 仅本机使用）。

## 二、助手可用接口（5 个）

| 接口 | 方法 | 用途 |
|---|---|---|
| `/api/status` | GET | 应用身份/版本、引擎可用性与原因、OCR 可用性、输出格式与预设 |
| `/api/tasks` | GET | 列出全部任务（本次运行期间） |
| `/api/task/{id}` | GET | 按 ID 查单个任务（含 `output_exists` 产物在盘校验） |
| `/api/assistant/convert` | POST | 按本机绝对路径提交转换（不重复上传） |
| `/api/cancel` | POST | 按任务 ID 取消（仅“转换中”状态可取消） |

任务状态机：`queued → converting → done / failed / skipped / cancelled`。
- `skipped` 不是失败：已存在同产物（默认不覆盖）或源=目标格式。
- 失败原因看 `error`（通俗）；深入排查才看 `error_detail`（引擎原始输出）。
- 进度只有 `converting` 中有意义（0~100 整数）。

## 三、请求/响应示例（assistant/convert）

请求（PowerShell）：

```powershell
$body = @{
  paths = @("D:\books\样本.epub", "D:\books\notes.exe")
  format = "pdf"
  output_dir = "D:\books\converted"
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$url/api/assistant/convert" -ContentType "application/json" -Body $body
```

响应 201（部分接受）：

```json
{
  "accepted": [{
    "id": "ab12cd34ef56", "kind": "convert", "name": "样本.epub",
    "format_in": "epub", "format_out": "pdf", "status": "queued",
    "status_label": "排队中", "progress": 0,
    "output_path": "D:\\books\\converted\\样本.pdf", "output_dir": "D:\\books\\converted",
    "created_at": 1797852800.5
  }],
  "rejected": [{ "path": "D:\\books\\notes.exe", "reason": "不支持的输入格式" }],
  "output_dir": "D:\\books\\converted"
}
```

完成后轮询 `GET /api/task/ab12cd34ef56` 直到 `status` 离开 `queued/converting`；`done` 时 `output_path` 即产物绝对路径。

## 四、安全模型（不要绕过）

- 服务只绑 `127.0.0.1`；所有请求 Host 必须是本机（挡 DNS rebinding）。
- 写请求（POST）校验 `Origin`/`Referer`/`Sec-Fetch-Site`（挡浏览器跨站 CSRF）。**助手作为非浏览器进程调用时不带 Origin/Referer 头即可（现有防护放行）；不要替用户放开 CORS 或加通配头。**
- 引擎未安装时 `/api/assistant/convert` 返回 409 + `hint`：**助手不代装引擎**，引导用户在书渡界面操作（安装能力本次不开放给助手）。
- 同样不开放：修改设置、创建快捷方式、安装引擎。

## 五、限制与已知边界

- 任务记录在内存中，程序重启即清空（转换产物在盘不受影响）。
- 单 worker 串行转换：大量文件会排队，`queued` 是正常状态。
- `/api/cancel` 只对 `converting` 有效；`queued` 任务建议……实际上当前接口对 queued 任务取消会返回 400（「任务不存在或不在转换中」），这是已知边界。
- 上传通道（`/api/upload`，浏览器页面用）对助手不是必需的；若助手坚持用它，注意 `upload_limit_mb` 上限（默认 200MB），超过会被 413 拒绝——大文件请走 `/api/assistant/convert` 路径模式（无大小限制，因为不复制文件）。
- OCR/扫描版 PDF 通道（`/api/ocr`）本次未纳入助手契约范围。

## 六、版本与变更纪律

- 契约版本 1.7.0（应用版本 1.6 + 助手层）。字段只增不改不删；改动必须同步 `openapi.json`。
- 后端测试：`python -m pytest tests/test_webapp.py -q -m "not slow"`（151 项，含助手接口 15 项）。
- 仓库：`D:\zhuomian\opencode项目开发\电子书转换器`，main 分支；改动均已 commit。
