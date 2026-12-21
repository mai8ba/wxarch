# wxarch CLI 速查

运行前提：`PYTHONPATH=<SKILL>/scripts`，在用户项目目录执行（`WXARCH_HOME` 可改数据根目录，默认当前目录）。数据：`data/wxarch.db`（SQLite）；产物：`archive/`。

**平台要点**：Windows 用 `wxarch.cmd`；macOS 用 `wxarch.sh` / `python3 -m wxarch`。`harvest_mem.py` 仅 Windows（macOS 返回码 2 并提示替代路线）。macOS 上 PDF 自动查找 `/Applications/{Google Chrome,Microsoft Edge,Chromium}.app`，Word 依赖 `pip install pypandoc-binary`（找不到 pandoc 时自动用其内置可执行文件；`WXARCH_PANDOC` 可指定）。macOS 系统代理需手动设置，`wxarch cert --install` 会把 PEM 转 DER 后用 `security add-trusted-cert` 导入登录钥匙串。

## 命令表

| 命令 | 作用 | 关键参数 |
|---|---|---|
| `probe <url>` | 只解析文章链接：标题 / 公众号 / `__biz` / 发布时间 | `--json` |
| `fetch-url <url>` | 单篇归档（不需凭证） | `--md-only` `--pdf-only` `--docx-only` `--pdf` `--docx` `--no-raw` |
| `harvest_mem.py --biz <biz> --out links.txt` | **从微信进程内存提取全量文章链接**（脚本在 scripts/，不在 wxarch 包内） | 见 SKILL.md Step 2 |
| `harvest_stats_ui.py --biz <biz> --out stats_ui.json [--fill-db]` | **PageDown 翻微信主页 + UIA 采「阅读/赞」并按标题回填 DB**（仅 Windows，需 uiautomation/pyautogui） | 见 SKILL.md Step 2 / Step 4 |
| `import <file>` | 导入清单及可识别的标题与发布时间，下载需有效微信长链接 | TXT、JSON、JSONL、CSV、TSV、XLSX、旧下载记录 |
| `import-album <url>` | **[免登录] 从一篇文章找全部合集，翻出整号文章清单（只读出 `album_links.json`）** | `--biz` `--out 文件` `--apply` 写库 `--delay 0.3` |
| `mac-login` | **[macOS] 无界面采集：本地代理+PAC 域名白名单（只拦 mp.weixin.qq.com），打开一篇文章即自动读凭证、拉全量；默认只读出 macfull_links.json** | `--port 8899` `--timeout 300` `--out 文件` `--apply` 写库 `--fetch-md` `--no-proxy` |
| `import-weread probe` | **[macOS] 免费探测微信读书登录态与 Chrome 调试端口，不抓文章** | |
| `import-weread fetch` | **[macOS] 微信读书通道拿全量清单，短链解析成长链；默认只读出 `weread_links.json`** | `--pages N` `--out 文件` `--apply` 写库 `--no-resolve` `--resolve-timeout 20` |
| `import-macfull --cred <mp.json>` | **[macOS] 用真实微信凭证调 `/mp/author` 拉整号全量；默认只读出 `macfull_links.json`** | `--cred 文件` 必填 `--out 文件` `--apply` 写库 `--delay 0.8` `--max-pages 2000` |
| `guide [文件或目录]` | 打开本机核对窗口 | Windows 可用 `scripts/wxarch-check.cmd` |
| `audit [关键词]` | 逐篇核对清单、正文和阅读数据 | `--source` `--from-article` `--expected` `--report` `--strict` `--json` |
| `search [关键词]` | 本地检索，默认展示 20 条 | `--scope body` `--any-word` `--with-body` `--json` |
| `export [关键词] -o 文件名` | 导出 CSV、Excel、MD 合集、Word/PDF 文字版、离线 HTML 或 JSONL | `--links-only` `--with-body` `--checkpoint 文件.json` |
| `metrics stats_ui.json --biz 目标biz` | 预览单个号的标题匹配，跳过重名 | `--json` `--apply` 明确写入 |
| `fetch` | 批量处理入库链接 | `--plan` `--report` `--selection` `--from-article` `--failed-only` `--biz` 可重复或 `--all-accounts` `--range` 可重复 `--limit N` 每号上限 `--delay 0.5` `--workers 6` `--pause-every 0` `--pause-seconds 60` `--md-only` `--pdf-only` `--docx-only` `--pdf` `--docx` `--no-raw` `--retry-failed` |
| `status` | 看每个号的文章总数 / 各状态 / 目录 | `--biz` |
| `list` | 用凭证翻 `getmsg`（仅微信 3.9.x + capture 路线） | `--biz` `--max-pages 5` `--delay 4` `--restart` |
| `capture` | 本地代理抓 getmsg 凭证（4.2+ 实测无效） | `--once` `--duration` `--no-proxy` `--upstream` |
| `creds set --url` / `creds list` | 导入/查看凭证 | |
| `proxy on\|off\|status` | Windows 系统代理开关（自动备份/还原） | `--port` |
| `cert [--install]` | mitmproxy 根证书路径/导入 | |

`--from-article` 也适用于 search 和 export。`--failed-only` 只处理失败项，`--retry-failed` 同时包含新文章。使用 `--selection` 时按选单与本地库交集处理，覆盖未显式限制的多个账号。未登记成功的已写文件需先核对，命令返回 2。

详见 [本地资料库与导出](library.md)。search、audit、export 不联网，支持重复提供 --source、--biz、--account、--range、--body-state、--status。还可用 --selection、--missing-word、--metrics、--author、--position、--read-gt 和 --sort。PowerShell 使用 scripts/wxarch.ps1 传递长链接，命令提示符使用 scripts/wxarch.cmd 并为链接加双引号。Excel 读写依赖 requirements-excel.txt。

`audit --strict` 发现正文不完整或无匹配记录时返回 2。下载退出码：0 正常；1 错误；2 触发风控 / 连续失败被暂停（进度已保存，稍后重跑即可）。

## 状态含义

- `new` 待抓；`done` 已归档；`deleted` 已删除/违规不可见；`skipped` 非图文（视频/分享页）；`failed` 单篇失败（可 `--retry-failed` 重试）。
- 验证页拦截：单篇等 8 秒重试一次仍被拦 → 记 `failed` 继续；连续 3 篇（或连续失败 5 篇）→ 停抓，未完成的保留 `new`。

## 产物结构

纯 MD（`--md-only`）：
```
archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.md      # 平铺；次条加 _idx；无图/无 html/无 meta
```

纯 PDF（`--pdf-only`）：
```
archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.pdf     # 平铺；图片内嵌；次条加 _idx；临时 HTML/图片渲染后即删
```

纯 Word（`--docx-only`）：
```
archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>.docx    # 平铺；图片内嵌；次条加 _idx；需要 pandoc/pypandoc-binary
```

富格式（默认）：
```
archive/<公众号名>_<biz 后 6 位>/<YYYY-MM-DD_HHMM>_<标题>/
  index.html   清洗后的完整页面（脚本/事件属性/javascript: 已清，图片指向 images/）
  index.md     标题 + 公众号/作者/发布时间/原文链接 + 正文（图片相对路径）
  raw.html     原始页面（4MB，--no-raw 可关）
  meta.json    biz/gh_id/account/title/author/publish_ts/url/mid/idx/sn/images/pdf/docx/warnings
  images/001.jpg…  正文图片（data: URI 也会展开；下载失败回退为原外链）
  index.pdf / index.docx   可选（--pdf 用本机 Edge/Chrome 无头；--docx 需 pandoc）
```

## 环境变量

| 变量 | 作用 |
|---|---|
| `WXARCH_HOME` | 数据根目录（默认当前工作目录） |
| `WXARCH_DEBUG=1` | `capture` 时打印所有 `qq.com/weixin.com` 请求（域名+路径+参数名） |
| `WXARCH_BROWSER` | 生成 PDF 的浏览器路径（默认找 Edge/Chrome） |
| `WEREAD_TOOL_DIR` | `import-weread` 用：weread-mp-fetcher 的 `tool` 目录（默认 `~/.weread-mp-fetcher/tool`） |

## 自检（改代码后）

在技能目录运行离线测试，使用临时库，不需要启动微信。

~~~bash
python -B -X utf8 -m unittest discover -s tests -p "test_*.py"
~~~
