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
| `import <file>` | 导入链接清单（txt / JSON 列表 / 旧工具下载记录） | |
| `fetch` | 抓 `status=new` 的文章 | `--biz` `--limit N` `--delay 0.5` `--workers 6` `--pause-every 0` `--pause-seconds 60` `--md-only` `--pdf-only` `--docx-only` `--pdf` `--docx` `--no-raw` `--retry-failed` |
| `status` | 看每个号的文章总数 / 各状态 / 目录 | `--biz` |
| `list` | 用凭证翻 `getmsg`（仅微信 3.9.x + capture 路线） | `--biz` `--max-pages 5` `--delay 4` `--restart` |
| `capture` | 本地代理抓 getmsg 凭证（4.2+ 实测无效） | `--once` `--duration` `--no-proxy` `--upstream` |
| `creds set --url` / `creds list` | 导入/查看凭证 | |
| `proxy on\|off\|status` | Windows 系统代理开关（自动备份/还原） | `--port` |
| `cert [--install]` | mitmproxy 根证书路径/导入 | |

退出码：0 正常；1 错误；2 触发风控 / 连续失败被暂停（进度已保存，稍后重跑即可）。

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

## 自检（改代码后）

```bash
python -m unittest discover -s tests -p "test_*.py"     # 58 个用例（含 macOS 兼容性与数据层），默认不联网
```
