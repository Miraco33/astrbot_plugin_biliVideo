# 远端维护与更新

## 仓库定位

- 自用维护源：https://github.com/Miraco33/astrbot_plugin_biliVideo
- 上游：https://github.com/storyAura/astrbot_plugin_biliVideo
- 初始上游版本：v2.1.0
- 初始上游提交：7cfb5ef0c365e35949e8afd5ff0eca7a513924cb
- 首个 fork 版本：v2.1.1（仓库身份、维护规则与发布检查初始化）。
- 当前维护版本：v2.3.5。显示名 biliVideo（自用维护），name 和 author 保持原值。
- 正式源码和文档只保存在 GitHub；部署环境继续保存运行代码、凭据及持久化数据，不建立新的长期本地开发工作区。
- 本仓库公开可见，不向插件市场或包仓库分发；保留 fork 与原作者归属。

## 文件职责

- AGENTS.md：稳定维护规则和每次更新/发布的脱敏要求。
- docs/KNOWN_ISSUES.md：证据、源码风险、验证缺口和待处理事项。
- CHANGELOG.md：已经完成的正式变更及验证。
- 本文件：更新来源、稳定分支、维护与回滚流程。

不把会话描述直接升级为当前部署事实，不另建工具专属记忆文件。

## AstrBot 控制台更新来源

依据 AstrBot 官方 v4.28.2 源码核对：

1. 插件 name=astrbot_plugin_bilivideo、author=storyAura 保持不变，避免配置与插件身份迁移。
2. metadata.yaml 的 repo 指向本 fork，但 AstrBot 还会持久化独立的安装来源。
3. 已有 market 来源记录时，仅更改 metadata.repo 或重载不足以完成切源。
4. 官方切换方式是通过“从 GitHub/仓库安装”输入本 fork URL，覆盖同名已安装插件；不要先卸载。
5. 安装成功后核验 install_method=repository、安装来源 repo 指向本 fork、原目录和配置/订阅保留。
6. 后续更新下载本 fork 默认分支源码 ZIP。GitHub Release 或标签不自动决定部署版本。
7. 仓库直装插件可能没有市场版本更新提示，使用已安装插件的更新/强制更新入口。
8. 同名安装/更新会自动重载插件，不需要因此重启整个容器。

依赖边界：v4.28.2 会预检 requirements，全部满足时跳过安装；缺失、版本不符或预检失败可能调用安装器。先核验实际环境和依赖，再执行切源；requirements 相同不能单独证明依赖零变更。首个 fork 提交保持上游 requirements 原文。

源码依据：
- [PluginService](https://github.com/AstrBotDevs/AstrBot/blob/v4.28.2/astrbot/dashboard/services/plugin_service.py)
- [PluginManager](https://github.com/AstrBotDevs/AstrBot/blob/v4.28.2/astrbot/core/star/star_manager.py)
- [PluginUpdater](https://github.com/AstrBotDevs/AstrBot/blob/v4.28.2/astrbot/core/star/updater.py)

## 每次维护和发布

1. 读取本仓库规则、当前默认分支及未完成问题；先确认工作基线。
2. 比较上游变更，逐项决定是否移植；保留自用修复，避免无条件同步覆盖。
3. 修改后检查新增/修改的代码、文档、提交说明和附件，不上传运行数据。
4. 在写入 GitHub 前人工脱敏；运行 publication-check、相关测试及现有 CI。
5. 只把验证通过的变更合入默认分支，更新 metadata.yaml 版本及 CHANGELOG。
6. 按需在控制台更新；分别确认加载、配置保留、字幕/音频路径、生成、发送返回值与客户端收到。
7. 把脱敏后的部署结果、提交和未验证范围写回仓库。不要把任务完成写成用户已收到。

CI 在远端运行，不使用生产凭据。扫描不能证明历史或所有二进制无敏感信息，新增图片/附件仍需人工检查。
2026-10-19 人工查看继承图片：两张 QQ 演示截图含头像、昵称及真实对话，已从当前版本移除；上游历史仍保留，不改写历史。两个卡通 logo 未见登录态或会话信息，版权来源未独立核实。

## 处理预算与取消

默认下载 150 秒、转写 180 秒，均受 processing_timeout 总预算约束；阶段预算相加不等于额外获得总时长。字幕路径优先，不因新增备用提供商而自动传输音频。
取消会设置协作事件并清理独立任务目录。已经进入同步 requests 或 ffmpeg 的调用不能由 asyncio 立即强制终止；在 socket 返回或下一检查点退出，并在晚到结果回调再次清理。不要把命令已返回理解为所有底层线程已立刻停止。

## 媒体文件与重试

音频和字幕下载各自使用 `audio/job_*` 目录。同一次下载刷新源地址时会继续使用任务内的 `.part`，不得按后缀清空整个目录。字幕解析完成后清理任务目录，转写流水线在结束或取消后清理音频，晚到的后台结果另有清理回调。进程异常退出可能留下文件，目录年龄不能单独证明任务已结束。

旧版直接写在 `audio` 根目录的 MP3、SRT、下载残片和 `search_audio` 根目录的旧字幕不参与当前重试。订阅重试读取任务记录，必要时重新获取音频。必剪续传只在内存中匹配相同音频内容。清理旧文件前应限定到已核实的普通文件，排除活动任务、打开文件、链接、人工留存和唯一历史副本。若原视频已经下架，旧音频或字幕可能无法重新取得。不要清空整个插件数据目录。

`images/note_*.png` 可能由消息组件按路径延迟读取，应保留在途图片及历史回放仍引用的文件。当前没有按天自动删除这些图片的约定。`search_results` 下的文本是导出的转写成果。订阅记录、摘要正文、分卡进度和已发回执都应保留，勿将它们作为媒体缓存清理。

## 生产部署记录（2026-10-19）

14:53（Asia/Shanghai）从本 fork 正式仓库链接同名覆盖安装。该源码 [b059921](https://github.com/Miraco33/astrbot_plugin_biliVideo/commit/b05992100e2668a8d4bc6dc99046da1eefa19af7) 的 [CI](https://github.com/Miraco33/astrbot_plugin_biliVideo/actions/runs/39212075549) 全部成功；requirements 与上游基线字节一致，安装日志也明确预检满足并跳过依赖安装。

刷新 Dashboard 后，来源窗口选中“直接使用仓库地址”，目的地为本 fork，版本 v2.2.0。实际加载记录确认登录状态加载、定时器、三个 AI 工具和 plugin ready；14:57 插件热重载后再次通过健康命令验证原配置和 1 个订阅仍可读。备用 ASR 保持关闭。

没有卸载插件、重启容器或手动更改游标/数据库/凭据。没有通过 SSH 读取实际安装目录代码哈希、镜像 ID 或挂载关系，不能把源码提交号表述为已独立测得的运行目录哈希。
真实失败视频的下载/转写/生成，以及 QQ 平台发送返回值、客户端收到仍待用户验收，见 [已知问题](KNOWN_ISSUES.md)。

## 回滚

保留切换前的代码基线及部署环境受限备份。回滚代码不等同于回滚数据库或订阅状态。
不得为回滚直接覆盖运行中的数据；数据恢复和容器变更按部署环境授权执行。
v2.2.0 部署时使用的安装源码来自 main@b05992100e2668a8d4bc6dc99046da1eefa19af7；功能代码提交 8d1e0c4，完整验证与验收范围见上节。

新订阅状态向后兼容旧文件：懒加载 last_seen_bvid，新增 delivery_jobs 保存未完成任务，不删除原字段。旧版本不理解 delivery_jobs，回滚前先停用定时推送并评估未完成任务；不要通过回滚游标制造补发。代码回滚不能提供跨版本恰好一次投递保证。

v2.3.0 在旧文件上追加动态游标、动态队列和独立的总结投递记录。首次成功检查已有订阅的动态时只建基线。v2.2.0 把旧投递字段视作合并通知的回执。新版用该字段保存基础通知回执，回退前须检查待投递总结并保留回退前后的状态快照。恢复旧状态快照可能重发更新期间已确认的通知。

## 许可和归属

- LICENSE 保留 storyAura 与 BiliNote / Jeffery Huang 的两段 MIT 归属。
- Noto Sans SC 保留 fonts/NotoSansSC-LICENSE.txt（SIL OFL）。
- JetBrains Mono 保留 fonts/JetBrainsMono-LICENSE.txt（官方 SIL OFL 文本）。
- 字体许可不改写为 MIT。已核对继承 JetBrains 字体内部 Version 2.211、版权及 OFL 元数据；文件字节与已检查的官方发布版本不一致，可能为子集，未找到可重现构建。Noto 来自上游 GB2312 子集提交与许可，也未复现构建。当前保留上游字节和归属，不声称为官方发布包原样文件。

## 2026-12-26 订阅推送与总结复核

[功能提交检查](https://github.com/Miraco33/astrbot_plugin_biliVideo/actions/runs/51919915704)覆盖 Python 3.10 至 3.12、Ruff 和发布检查。已核对运行环境中受影响的四个源码文件和配置结构，与功能提交 92f7f1a 一致。两项已有私聊分页任务均有基础通知和全部摘要页的发送确认。未向客户端另发测试消息，未核实终端实际收件。

仓库版本更新至 v2.3.5。上述记录取自版本标识仍为 v2.3.4 的运行环境。本次未执行插件安装或重载。出现回归时可回到上一稳定提交 250ffe0，保留订阅及回执，先核对未完成的分页任务。
