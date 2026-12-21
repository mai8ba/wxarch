# wxarch — 微信公众号整号归档 CLI

给一个公众号文章链接，把文章抓下来存成 **HTML + Markdown**（可选 PDF / Word）的本地归档工具。纯本地运行，数据都落在当前目录。

## 1.5.3 macOS 整号通道（无需 Windows 内存提取）

macOS 上补了四条拿「整号文章清单」的路（默认只读，加 `--apply` 才写库；都不动系统全局代理）：

- `import-album <文章链接>`：免登录合集通道，从文章页提取 `album_id` 翻合集
- `import-macfull --cred <mp.json>`：真实微信凭证调 `/mp/author` 游标分页拉全量（实测 878 篇 / 31 页）
- `mac-login`：无界面采集——本地 HTTPS 代理 + **PAC 域名白名单**（只拦 `mp.weixin.qq.com`，其他走原代理/VPN）+ 文章页注入读凭证 → 自动拉全量，退出/异常自动还原代理（实测跑通）
- `import-weread`：微信读书通道（需 Chrome 调试端口并登录微信读书）

另外修复了图文/图片类页面（正文在 `content_noencode`）被误判成「视频/分享类」跳过的问题。详见 `skill/SKILL.md` 的 Gotchas 13–22。

## 1.2.0 归档核对与任务预览

PowerShell 请使用 `wxarch.ps1` 直接传递含 & 的文章长链接。若系统不能运行脚本，可在项目根目录用 `python -m wxarch`。

Windows 双击 `wxarch-check.cmd`，或将已下载的文章文件夹拖到它上面。选择本地资料后，可以粘贴同一公众号的一篇文章链接来缩小范围，也可以指定一份已知清单逐篇查缺。选择一个与输入目录分开的保存位置，生成的 HTML 直接在浏览器中打开。图形入口使用带 Tk 的 Python，默认用系统 Python，命令行核对无需 Tk。

```powershell
.\wxarch.ps1 audit --source ".\旧文章" --expected ".\索引.csv" --report ".\结果\核对.html"
.\wxarch.ps1 fetch --all-accounts --limit 20 --plan --report ".\结果\预览.html"
.\wxarch.ps1 fetch --selection ".\选单.json" --failed-only --plan
```

`audit`、`search`、`export` 和 `fetch` 都支持 `--from-article "文章链接"`。长链接按账号标识定位本地记录，短链接需要在清单中有唯一归属。一篇文章只能定位发布它的账号。核对页区分原文链接、可读文字和阅读点赞记录，支持按公众号、最近篇数和日期筛选，导出 CSV 或保存跨页选单。保留报告时请注意其中含有文章标题与原文链接。

`fetch --plan` 只读预览已入库清单。执行已确认的任务时，去掉 `--plan` 可按选单归档有权限保存的公开文章。加 `--report` 生成进度快照，刷新文件查看进度。详情见[任务核对和选单](skill/references/library.md)。

## 1.1.0 本地资料库

已有微信 HTML、Markdown 归档、ZIP 或文章清单时，可以直接在本机核对、搜索和导出。以下示例在仓库根目录运行，输入和输出分开放置。没有指定 `--source` 时读取当前项目的归档数据库。

~~~powershell
.\wxarch.ps1 audit --source ".\旧文章" --json
.\wxarch.ps1 search "知识库 复盘" --source ".\旧文章" --scope body --limit 10
.\wxarch.ps1 export --source ".\旧文章" --with-body -o ".\结果\文章资料库.html"
.\wxarch.ps1 export --source ".\清单.csv" --read-gt 5000 --links-only -o ".\结果\高阅读文章.csv"
~~~

打开导出的 HTML 可查正文、查看发文日历、跨页勾选并保存选单。导出清单时区分缺失、精确数、约数和下界。正文没有文字的图片、媒体和分享页可单独核对。使用 `--checkpoint` 可增量导出本地新增或变更的记录。查阅[资料库手册](skill/references/library.md)了解选单、统计口径和批量处理。

Excel 读写需运行 `python -m pip install -r requirements-excel.txt`。Word 文字版可使用 python-docx 或 Pandoc。通过启动脚本从其他目录运行时，数据目录默认跟随调用者，可用 `WXARCH_HOME` 指定。命令行版优先用项目虚拟环境，解释器可通过 `WXARCH_PYTHON` 覆盖。

## 先读：实测状态与已知限制

| 能力 | 状态 | 说明 |
|---|---|---|
| 单篇 `fetch-url`（短链 `/s/xxxx`） | ✅ 实测可用 | 已用测试链接验证：标题/公众号/时间/10 张图/HTML/MD/PDF 全部正确 |
| 整号 `capture` → `list` → `fetch` | ⚠️ 微信 4.2.1.11 上不工作 | 设计原理：本地代理抓电脑版微信内置浏览器的 `profile_ext?action=getmsg` 凭证。**新版公众号主页（2025 改版后的 SPA 页面）的 `mp.weixin.qq.com` 请求不走系统代理**——实测抓包日志里同机其它域名（`res.wx.qq.com` 等）都能抓到，`mp.weixin.qq.com` 一条都没有。微信 3.9.x 老版内置浏览器才是这套的设计场景 |
| 长链接直接抓 | ⚠️ 会被拦 | `mp.weixin.qq.com/s?__biz=…&mid=…&idx=…&sn=…`（不带 `chksm`）现在 302 到 `/mp/wappoc_appmsgcaptcha` 验证页；带 `chksm` 的长链接或 `/s/<token>` 短链正常。被拦会标记为 blocked，单篇记 failed 继续，连续 3 篇才按整体风控停抓 |
| 微信 4.2+ 拿不到列表的替代办法 | ✅ 实测可用（见 `tools/harvest_mem.py`） | 页面加载完文章列表后，文章对象（含带 `chksm` 的长链接）留在微信内置浏览器进程内存里。滑到「已无更多消息」后用 `tools/harvest_mem.py --biz <__biz>` 扫内存导出链接 → `wxarch import` → `wxarch fetch --md-only`。2026-12-17 实测「白鸽美育IP孵化」1485 篇全部拿到并归档 |
| 系统代理被回写 | ⚠️ 需留意 | 本机开着 Clash Verge 等接管系统代理的软件时，它会每隔十几秒把系统代理改回自己的端口。`capture` 期间要么临时关掉 Clash 的“系统代理”开关，要么用 `wxarch proxy on --port 8899` 反复重设（退出用 `wxarch proxy off` 还原） |

> 微信 4.x 要整号归档的现实路径：**内存提取法**（本项目内置）——微信里把目标公众号主页滑到「已无更多消息」后，`tools/harvest_mem.py` 从微信进程内存里提取全部带 `chksm` 的文章链接 → `wxarch import` → `wxarch fetch --md-only`。也已封装成 WorkBuddy Skill：见下方「作为 Skill 使用」。
> 其它备选：自己的公众号后台（`searchbiz + appmsg?action=list_ex`）、第三方数据 API 拿到链接清单后 `import` + `fetch`。

## 安装

```bat
cd wxarch
uv venv .venv --python 3.13
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
```
（uv 下载超时可换镜像：`UV_HTTP_TIMEOUT=240 uv pip install --python .venv\Scripts\python.exe -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt`；或 `pip install -r requirements.txt`）

依赖：`httpx`、`lxml`、`markdownify`、`psutil`（`requirements.txt`，轻量核心）。`mitmproxy` 只有 `capture` 路线需要：`pip install -r requirements-capture.txt`（微信 4.2+ 用不到，见上方限制）。Word（`--docx-only` / `--docx`）需要 pandoc：`pip install -r requirements-word.txt`（`pypandoc-binary` 自带 pandoc 可执行文件，无需另装）。PDF 用本机 Edge/Chrome 无头打印（无需装包）。

## 快速开始

```bat
:: 0) 单篇：给链接直接归档（短链最稳）
.venv\Scripts\python.exe -m wxarch fetch-url "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w" --pdf

:: 1) 整号（设计流程，见上方微信版本限制）
.venv\Scripts\python.exe -m wxarch capture --once          :: 抓凭证：在电脑版微信里打开目标公众号主页
.venv\Scripts\python.exe -m wxarch list --max-pages 5      :: 用凭证翻页拉文章列表（断点自动续翻）
.venv\Scripts\python.exe -m wxarch fetch --limit 20 --pdf  :: 抓正文/图片并落盘
.venv\Scripts\python.exe -m wxarch status                  :: 看各状态数量

:: 2) 备选：从链接清单导入（纯文本一行一条 / JSON 列表 / 旧工具下载记录 JSON）
.venv\Scripts\python.exe -m wxarch import links.txt
.venv\Scripts\python.exe -m wxarch fetch --limit 10

:: 3) 纯 Markdown / 不要图片（平铺 .md，不下载图片、不写 HTML/meta）
.venv\Scripts\python.exe -m wxarch fetch --biz <__biz> --md-only --workers 6 --delay 0.5

:: 4) 微信 4.2+ 拿列表：页面滑到底后从微信内存提取链接（需 64 位 Python + psutil）
python tools\harvest_mem.py --biz <__biz> --out links.txt
.venv\Scripts\python.exe -m wxarch import links.txt
.venv\Scripts\python.exe -m wxarch fetch --biz <__biz> --md-only --workers 6 --delay 0.5

:: 5) 只想看一个链接属于哪个号 / 拿 __biz（不下载不落盘）
.venv\Scripts\python.exe -m wxarch probe "https://mp.weixin.qq.com/s/_jT7xTm5R-ZuLipjb31tuw"
```
也可以直接用项目根目录下的 `wxarch.cmd`（等价于 `python -m wxarch`）。

## 作为 Skill 使用

本仓库自带 WorkBuddy / Claude 技能封装，位于 **`skill/`** 目录，已安装到 `~/.workbuddy/skills/wechat-mp-batch-download/`：

| 项 | 值 |
|---|---|
| Skill 名称 | `wechat-mp-batch-download`（公众号批量下载） |
| 触发示例 | “把这个公众号的所有文章下载成纯 MD” / “把 `<文章链接>` 这个博主的全部文章抓下来” / “导出某公众号历史文章备份” |
| 安装位置 | `~/.workbuddy/skills/wechat-mp-batch-download/`（`SKILL.md` + `scripts/`（wxarch 包 + harvest_mem.py）+ `references/`） |
| 手动安装 | 把仓库 `skill/` 目录整个复制到 `~/.workbuddy/skills/wechat-mp-batch-download/` 即可 |

技能内的工作流：`probe` 识别 `__biz` → 微信主页滑到「已无更多消息」→ `harvest_mem.py` 取全量链接 → `import` → `fetch --md-only --workers 6` → 校验交付（详见 `skill/SKILL.md`）。

## 平台支持（Windows / macOS）

| 能力 | Windows | macOS |
|---|---|---|
| `probe` / `fetch-url` / `import` / `fetch`（`--md-only` / `--pdf-only` / `--docx-only`） | ✅ 实测 | ✅ 代码通用：PDF 会在 `/Applications` 下找 Chrome/Edge/Chromium，Word 用 `pypandoc-binary`；macOS 真机未实测 |
| 整号链接：`harvest_mem.py`（微信进程内存） | ✅ 实测 | ❌ 不适用：依赖 Windows 进程内存 API；在 macOS 运行会给出提示并返回退出码 2 |
| 整号链接（macOS 专属）：`import-album` / `import-macfull` / `mac-login` / `import-weread` | — | ✅ `mac-login`、`import-macfull` 实测跑通；`import-album` 免登录合集；`import-weread` 需微信读书登录 |
| 整号链接：`capture` + `list`（getmsg 凭证） | ⚠️ 微信 4.2+ 新版主页不走系统代理，实测无效 | ⚠️ 可试：需手动设系统代理 + 信任根证书；微信 Mac 是否放行未实测 |
| 系统代理自动切换 | ✅ `wxarch proxy on/off` | ⚠️ 手动：系统设置 → 网络 → 代理 → HTTP/HTTPS = `127.0.0.1:8899` |
| 根证书安装 | `wxarch cert --install`（certutil） | `wxarch cert --install`（PEM→DER + `security add-trusted-cert` 到登录钥匙串） |
| 启动脚本 | `wxarch.cmd` | `./wxarch.sh`（或 `python3 -m wxarch`） |

macOS 安装：`uv venv .venv --python 3.13 && uv pip install --python .venv/bin/python -r requirements.txt`，Word 再装 `requirements-word.txt`。整号导出优先准备链接清单（txt/JSON）后 `import`；想试抓包路线：运行 `wxarch cert --install` → 手动设置系统代理 → `wxarch capture --no-proxy` → 在微信 Mac 里打开目标公众号主页 → 若抓到凭证则 `creds list` / `list` → `fetch`。

## 命令表

| 命令 | 作用 | 常用参数 |
|---|---|---|
| `probe <url>` | 只解析文章链接：标题 / 公众号名 / `__biz` / 发布时间（不下载不落盘） | `--json` |
| `fetch-url <url>` | 单篇归档，不需要凭证 | `--md-only` `--pdf-only` `--docx-only` `--pdf` `--docx` `--no-raw` |
| `capture` | 起本地代理（默认 127.0.0.1:8899，自动切系统代理并在退出时还原），从微信流量截获 getmsg 凭证和列表 | `--once` 抓到凭证自动退出；`--duration 秒`；`--no-proxy`；`--upstream http://127.0.0.1:7897` |
| `cert` | 打印 mitmproxy 根证书路径 / `--install` 导入当前用户根证书库 | `--install` |
| `proxy on\|off\|status` | 手动切/还原/查看 Windows 系统代理 | `--port` |
| `creds set --url <URL>` / `creds list` | 从抓包工具里复制来的 getmsg 请求 URL 导入凭证 / 查看凭证（key 一般 20~30 分钟过期） | |
| `list` | 用凭证调 `profile_ext?action=getmsg` 翻页，按账号记录 offset 可中断续翻 | `--biz` `--max-pages 5` `--delay 4` `--restart` |
| `audit` | 按公众号核对清单、发布日期、正文和阅读覆盖 | `--source` `--strict` `--json` |
| `search [关键词]` | 跨号检索已有文字，默认多个词同时命中 | `--scope body` `--any-word` `--author` `--selection` |
| `export [关键词] -o 文件` | 输出 CSV、XLSX、MD、HTML、Word、PDF 或 JSONL | `--with-body` `--links-only` `--read-gt` `--checkpoint` |
| `metrics <文件> --biz 账号标识` | 预览已有阅读与点赞统计的标题匹配，跳过重名 | `--json` `--apply` 明确写入 |
| `import <file>` | 导入已有文章链接与可识别的标题、日期 | TXT、CSV、TSV、XLSX、JSON、JSONL、旧下载记录 |
| `fetch` | 处理已入库的待下载文章，可预览每号篇数 | `--plan` `--biz` 可重复或 `--all-accounts` `--range` 可重复 `--limit` 按号 `--delay 2.5` `--pause-every 50` `--pause-seconds 60` `--pdf` `--docx` `--md-only` `--pdf-only` `--docx-only` `--workers N` `--no-raw` `--retry-failed` |
| `status` | 看每个公众号的文章总数与各状态、列表进度、目录 | `--biz` |

退出码：0 正常；1 错误；2 触发风控/连续失败被暂停（进度已保存，稍后重跑即可）。

## 产物结构

```
archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>/
  index.html    清洗后的完整页面：脚本已删、事件属性/ javascript: 链接已清、图片指向 images/
  index.md      标题 + 公众号/作者/发布时间/原文链接 + 正文 Markdown（图片用相对路径）
  raw.html      原始页面（默认保存，--no-raw 关闭；微信文章页 95% 是 script，动辄 4MB）
  meta.json     biz/gh_id/account/title/author/publish_ts/url/mid/idx/sn/images/pdf/docx/warnings
  images/001.jpg…  正文图片（data: URI 内嵌图也会展开成文件；下载失败自动回退为原外链）
  index.pdf     可选（--pdf）；index.docx 可选（--docx，需 pandoc）
```

**纯 Markdown 模式（`--md-only`，不要图片）**：每篇只写一个文件，平铺在公众号目录下：
`archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.md`（不建子目录、不下载图片、不写 HTML/meta；Markdown 里的图片语法已剔除，文首保留 公众号/作者/发布时间/原文链接）。

**纯 PDF 模式（`--pdf-only`）**：每篇只写一个 PDF，平铺在公众号目录下：
`archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.pdf`（本地图片内嵌进 PDF；渲染用的 HTML+图片放在系统临时目录，打完即删；次条加 `_idx`）。用本机 Edge/Chrome 无头打印，每个 PDF 用独立临时 `--user-data-dir`，可配合 `--workers 3~4` 并发（实测 4 并发约 3~4 篇/分钟）。

**纯 Word 模式（`--docx-only`）**：每篇只写一个 `.docx`，平铺在公众号目录下：
`archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.docx`（图片内嵌进 docx；渲染用的 HTML+图片在系统临时目录，转完即删；次条加 `_idx`）。用 pandoc（`pip install pypandoc-binary` 自带）转换，速度很快（实测 6 并发 182 篇约 1~2 分钟），可与同名 `.pdf` 并存在同一目录。

## 数据与状态

- SQLite：`data/wxarch.db`；表 `creds` / `accounts` / `articles`，文章主键 `(biz, mid, idx)`（`sn` 会变，不用 URL 做键）
- 互动数据字段：`articles` 表含 `read_num` / `like_num` / `comment_num` / `share_num` / `reward_num` / `old_like_num` / `collect_num` / `ip_location` / `follower_num` / `is_original`；老库通过 `ALTER TABLE` 自动增量迁移（不清数据）。
  - 来源：`extract.py` 从文章页 JS 变量 `var read_num = "123" * 1`、`var like_num = …`、`var reward_total_count = …` 及新版 `window.cgiDataNew.user_info.appmsg_bar_data` 中提取，落库时优先 cgiDataNew；空值不写 0。
  - 限制：**匿名 HTTP 抓文章页时这些变量通常是空的**，真实互动数需要微信会话参数（竞品也靠"有效阅读参数"）。替代：主页开着时跑 `python tools/harvest_stats_ui.py --biz <biz> --out stats.json --fill-db`，用 PageDown 快速翻页 + UIA 采集 `article-item` 按钮名里的「阅读 X 赞 Y」，按标题回填 `read_num` / `like_num`（仅 Windows，需 `uiautomation`/`pyautogui`）。
- `accounts.list_offset / list_done`：翻页进度，`list` 中断后重跑自动续翻；`--restart` 从最新重扫检查新文章
- 文章状态：`new` 待抓 / `done` 已归档 / `deleted` 已删除或违规 / `skipped` 非图文（视频/分享页） / `failed` 单篇失败；验证页拦截单篇重试一次仍失败记 `failed` 继续，连续 3 篇才按整体风控停抓（保留 `new`）
- 文件名非法字符自动替换，标题截断 50 字（Windows 路径安全）

## 限速与风控

- 抓取默认每篇 2.5s + 随机抖动，每 50 篇长停 60s；列表每页间隔 4s + 抖动
- 命中 `ret=200013`（freq control）或验证页时自动停止并保存进度；等 30 分钟以上/换网络再重跑
- 只建议归档自己有权留存的内容，不要高频并发，不要用主力号；版权归原作者

## 测试

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
:: 或逐个跑：python tests\test_urls.py 等
```
测试使用临时数据库和本机回环 HTTP 服务。Excel 和 Word 测试的可选依赖见[测试说明](tests/README.md)。

## 环境变量

| 变量 | 作用 |
|---|---|
| `WXARCH_HOME` | 数据根目录（默认当前工作目录） |
| `WXARCH_DEBUG=1` | `capture` 时打印所有 `qq.com/weixin.com` 请求的域名+路径+参数名（排障用，不打印参数值） |
| `WXARCH_BROWSER` | 指定生成 PDF 的浏览器可执行文件路径（默认找本机 Edge/Chrome） |

## 项目结构

```
wxarch/
  wxarch/
    cli.py        命令行入口与参数
    config.py     路径与 UA
    db.py         SQLite：凭证/账号/文章
    urls.py       文章链接解析（长短链、&amp;、#rd）、文件名清理
    lister.py     getmsg 翻页解析与续翻
    extract.py    文章页解析：元数据/正文/图片/视频链接、脚本清理、风控页识别
    convert.py    Markdown / PDF（Edge/Chrome 无头）/ DOCX（pandoc）
    pipeline.py   单篇归档落盘、图片下载、批量 fetch 调度
    importer.py   链接清单导入
    library.py / local_html.py   只读资料与本地微信页面解析
    metrics.py    阅读与点赞数据的预览和匹配
    reports.py / reader.html    检索、核对、文件导出和离线阅读页
    capture.py    mitmproxy addon：截 getmsg 凭证与列表
    proxy.py      Windows 系统代理开关（含备份/还原）
  tests/          回归测试与 fixtures（见 tests/README.md）
  tools/
    harvest_mem.py  从微信进程内存提取文章链接（微信 4.2+ 抓包失效时的替代）
  skill/          WorkBuddy Skill 封装（SKILL.md + references/ + scripts/，与包同源同步）
  requirements-excel.txt   Excel 读写可选依赖
  requirements.txt / requirements-capture.txt / requirements-word.txt   核心依赖 / 仅 capture 需要的 mitmproxy / 仅 Word 需要的 pypandoc-binary
  data/ archive/  运行期数据（已 gitignore）
```
