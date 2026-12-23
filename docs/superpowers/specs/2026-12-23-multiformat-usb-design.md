# 书渡后端：多格式转换与 USB 自动转换（前端对接草案）

## 任务与结果保护

`POST /api/convert` 保留 `upload_ids`、`output_dir`、`preset`、`overwrite`。`format` 与 `formats` 二选一，按去空白、转小写后的首次出现顺序去重。先验证全部格式、上传记录、预设和目标路径；无效请求返回 400，引擎缺失返回 409，均不创建任务。每个源和目标组合各有一个 ID，同格式直接 `skipped`。OCR 仍走 `/api/ocr`。

```json
{"upload_ids":["u1"],"formats":["pdf","epub","PDF"],"preset":"default","overwrite":false}
```

201 响应示例（假设 u1 是 EPUB，仅列关键字段）：

```json
{"tasks":[{"id":"t1","upload_id":"u1","format_out":"pdf","status":"queued"},{"id":"t2","upload_id":"u1","format_out":"epub","status":"skipped"}]}
```

`POST /api/cancel` 传 `{"task_id":"t1"}`，成功返回 `{"ok":true}`。普通转换支持取消排队中或转换中的单项。上传转换失败时，重试只向 `/api/convert` 重新提交该项的 `upload_ids:["u1"]`、`format:"pdf"` 与原参数，新建 ID，不重跑整个批次。

普通转换先在输出目录内生成独立临时产物，成功且未取消才发布。默认不覆盖；显式覆盖也不得替换源文件或其他源的成功产物。批内不同源指向同一目标时整批拒绝，提示冲突。失败或取消只清理本次临时产物，不预删旧文件。

## USB 规则和发现

书渡独立识别 Windows USB 存储卷，以卷 GUID 为稳定 ID，不以盘符或卷标作为身份。仅支持可挂载的文件系统卷，不处理 MTP。复用 settings 保存规则，复用 watcher 巡检和路径任务队列，不依赖外部转换项目。

`POST /api/usb` 全量保存，空数组清空。`device_id` 原样使用 GET 返回的 ID，示例为占位值。规则必须明确启用；无效规则返回 400，保留旧配置。

```json
{"rules":[{"device_id":"volume-A","relative_dir":"Books","formats":["pdf","azw3"],"enabled":true}]}
```

`GET /api/usb` 与保存成功的 POST 均返回 200。离线的已配置卷保留在列表中。事件是近期状态提示，任务结果以 `/api/tasks` 为准。

```json
{"devices":[{"id":"volume-A","label":"阅读器","online":true}],"rules":[{"device_id":"volume-A","relative_dir":"Books","formats":["pdf","azw3"],"enabled":true}],"events":[{"device_id":"volume-A","status":"online","message":"设备已连接"}]}
```

`GET /api/tasks` 中的 USB 任务示例（节选）：

```json
{"tasks":[{"id":"t3","source":"usb","device_id":"volume-A","format_out":"pdf","status":"converting"}]}
```

## 文件边界与恢复

- 只扫描启用规则指定的相对目录。拒绝绝对路径、上级跳转和链接越界；入队和开转前核对卷身份与路径。连续巡检大小、修改时间稳定且文件可读后才转换。
- 方案 A：输出到电脑本地默认输出目录下的设备专属子目录，保留源相对目录。未配置时以书渡基目录下 `converted` 为默认值。若目标不在本地固定盘或与监听树重叠，停止并报告，不回写 USB。冲突不覆盖、不误记成功。
- 用卷 ID、源相对路径、文件指纹和目标格式区分工作项。记录在本机持久化，成功发布后才记完成；在途项不重复排队。拔盘取消该卷未完成项，禁止发布残缺产物。重连按新挂载位置重新检查，仅补未完成项，其他卷和普通任务不受影响。

## 验收

仅用临时目录、假引擎和注入的模拟设备测试。覆盖旧单选和 OCR、去重与整批校验、部分失败和单项重试/取消、冲突保护、禁用规则、文件写入中、目录逃逸、拔插及换盘符、原盘符被其他设备占用、重启去重。未经确认不探测真盘。前端完成后再做联调与冒烟，不修改 `webapp/static`。
