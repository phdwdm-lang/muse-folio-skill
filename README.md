# Muse Folio Skill

在本机 Muse Folio 图库中找设计参考、看原图和录屏片段，把准备借用的细节说清楚。

## 发给你的 AI Agent

> 请从 https://github.com/phdwdm-lang/muse-folio-skill/tree/main/skills/muse-folio 为我安装 Muse Folio Skill，自动检查本机依赖和安装结果，保留已有自定义内容，完成后告诉我如何使用。

适用于能访问本机文件、支持安装 Skill 的 Agent。首次使用时，按 Agent 的提示允许安装和读取指定资料库。如当前会话尚未加载新 Skill，请新开一个会话。

## 试一下

“我想给一排作品卡片做个好看的左右拖动效果，从我的 Muse Folio 收藏里找几个参考，先让我看原片再决定。”

## 更新

从 1.0.0 起，Agent 在使用 Skill 时先检查 GitHub 上的公开版本清单，十分钟内最多联网一次。检查只请求公开文件，不发送素材、搜索词或本地配置。网络异常时照常检索，一小时后再试。同一新版每天最多提醒一次。明确同意后才会安装指定版本，查到本地改动会停止替换。旧版本保留在 Skill 安装目录之外。

旧版没有检查功能。已安装旧版的用户可以把上面的安装说明再发一次给 Agent，先比对并备份已有安装。离线使用可设置 `MUSE_FOLIO_NO_UPDATE_CHECK=1`。直接使用检索脚本无需联网。

## 安装约定

- 安装整个 `skills/muse-folio` 目录，保留脚本、模板与说明的相对路径。使用 Agent 自己的 Skill 安装器和本机用户目录。已有同名目录先比较，一致就复用，有本地改动请先备份并征求同意。不要覆盖自定义文件。
- 这个仓库允许匿名下载。若安装器因 Python 证书链缺失而下载失败，Agent 可改用 HTTPS Git 方式安装同一目录。Codex 的安装器可加 `--method git`。无需用户登录 GitHub、提供令牌、关闭证书校验或修改系统设置。
- 本机需要 Python 3.9 或更新版。基础检索只用标准库。制作媒体预览时检查 ffmpeg 与 ffprobe，两者缺失仍可检索。额外安装依赖前请先说明用途。
- 安装后先在 Skill 目录运行 `python3 -B scripts/muse.py --help` 检查入口，不读取私人素材。用户授权后再执行 `python3 -B scripts/muse.py check`，核对所选资料库。找不到资料库时仍可完成安装，使用检索前需在 Mac 上创建或打开 Muse Folio 资料库。
- 支持 Mac 本地库格式 4。仅检索不需要另配模型密钥。制作素材分析所需的模型连接由 Muse Folio 应用管理。
- 脚本在本地读取资料库。Agent 使用检索结果时，内容可能按所用 Agent 的处理方式进入模型上下文。请只授权要使用的资料库。不要把图库、密钥、导出笔记或个人录屏提交到此仓库。

本仓库仅用于分发 Muse Folio Skill，Mac 应用单独提供。
