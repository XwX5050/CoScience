# 模型热切换与桌面启动优化设计

## 背景与实测

当前模型切换保存时读取一次钥匙串，重启 sidecar 时再读一次，随后等待 `/ready` 并整页刷新。03:09 的一次切换中，旧 sidecar 停止到新 sidecar 启动相隔约 17.4 秒。当前 2.1 GB 单文件 PyInstaller sidecar 每次就绪约 15 秒、首次 27.6 秒；同一后端直接运行 Python 只需 0.38–0.55 秒。onedir 原型首次为 7.3 秒，后续及新数据目录启动为 0.41–0.53 秒。

## 目标

- sidecar 改为 onedir 随包分发，去除每次启动的整包解压缩成本。
- 正常模型或供应商切换不重启 sidecar、不改变端口或握手、不整页刷新。
- 热应用覆盖 provider、mode、protocol、base URL、model、解析后的动态 headers、reasoning effort 和密钥。
- 在途模型调用使用同一份配置快照，不混用新旧配置。
- 密钥只保存在钥匙串和进程内存中，不写入 SQLite、日志、响应或前端持久存储。
- 同步放宽 PDF 默认解析上限至 600 秒、整轮任务预算至 1800 秒。

## 非目标

- 不改变 API 协议实现、动态请求头语法、证据校验或任务状态语义。
- 不引入新的前端或 Rust HTTP 依赖。
- 不取消启动失败、钥匙串超时或进程清理保护。
- 不承诺真实供应商成功率或网络请求延迟。

## onedir 构建与验收

`build_release.py` 使用 PyInstaller `--onedir`，产物为 `dist-sidecar/coscience-sidecar/coscience-sidecar` 及同目录依赖。Tauri 将整个目录映射到 `Contents/Resources/coscience-sidecar`，桌面壳启动其中的同名可执行文件。

构建记录和包校验对整个 sidecar 目录计算与安装位置无关的内容哈希，覆盖启动器和依赖库，不再只校验单文件。`verify_bundle.py` 从新的包内路径运行真实工作流。首次构建完整重建，不使用旧的单文件指纹跳过阶段。

## 热切换通道

新增 `PUT /api/v1/settings/provider`，接收完整运行配置。桌面壳解析动态 headers 后，使用当前 bootstrap 中的 loopback 地址和握手令牌，通过现有 `TcpStream` 发送 HTTP/1.0 请求；不将密钥交给 WebView，也不增加 HTTP 库。

后端在修改任何状态前验证全部字段。SQLite 的 `llm_runtime` 仍只保存 `mode/base_url/model`；provider、protocol、headers、reasoning effort 和 key 仅更新共享运行配置，其中解析后的 headers 与 key 不持久化。响应和日志不包含这些秘密。

如果 sidecar 未就绪或本地请求无法投递，保留现有重启回退。若 sidecar 明确返回配置校验错误，则直接向用户显示错误，不通过重启掩盖。

## 请求级配置一致性

`ModelGateway.complete_json` 开始时深拷贝当前 `Settings`，本次调用的目标解析、超时、协议适配器、模型、headers、key 和 reasoning effort 全部使用该快照。正在执行的调用继续使用旧配置；热切换后的新调用使用新配置。共享并发信号量和调用账本不变。

## 前端行为

保存成功后更新供应商、活动模型和相关查询缓存，按钮文案改为“应用中…”，成功提示明确“无需重启”。删除 `reloadRuntime()` 和 `window.location.reload()` 的模型切换调用。旧任务、论文页面、阅读位置和滚动状态不因模型切换重置。

## 验证

- 先运行失败测试：600/1800 默认值、热设置接口、秘密不持久化、调用配置快照、Rust 本地热应用请求、目录哈希和 onedir 路径。
- 验证拒绝非法协议、headers 或 reasoning effort 时运行配置不变。
- 验证前端不调用运行时重载或整页刷新，活动模型即时更新。
- 运行后端、前端、Rust 和 Chromium 回归，再执行真实 onedir 包内工作流。
- 最终桌面实测切换前后 sidecar PID 不变，并记录启动与切换耗时；本地开发签名未 Apple 公证的限制保持不变。

## 产品端 Mock 移除（用户已确认）

产品只展示和使用真实 API 模型。桌面默认供应商改为 DeepSeek 真实配置；已有设置中的 Mock 供应商在读取时迁移到 DeepSeek 或下一个可用的真实模型。删除当前供应商时切换到其他真实模型，至少保留一个可激活的真实模型。

启动或热切换缺少密钥时保留真实配置并显示可操作错误，不再回退 Mock。桌面通过 `COSCIENCE_ALLOW_MOCK=0` 禁止 SQLite 旧设置把运行模式改回 Mock。非法的 Mock 产品请求被拒绝，历史 Mock 产物仍保留来源标记，不篡改研究结果。

自动化测试继续使用 Mock 和 Replay，后端默认 `allow_mock=true`，只有桌面打包与桌面开发启动显式关闭。测试桩、离线 E2E 和供应商协议测试不删除。
