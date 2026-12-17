---
name: wechat-mp-batch-download
display_name: 公众号批量下载
display_name_en: WeChat Official Account Batch Downloader
version: 1.0.0
description: 批量下载微信公众号全部历史文章并归档为 Markdown/HTML/PDF。当用户给出公众号文章链接或公众号名，要「把这个号所有文章下载下来 / 导出成 MD / 抓取历史文章」时使用；含单篇归档与整号全量抓取（微信 4.x 内存取链接方案）。
---

# 公众号批量下载（WeChat MP Batch Download）

## 核心定位

给一个公众号文章链接（或公众号名），把这个号的全部历史文章抓下来：识别账号 → 拿全量链接 → 断点抓取 → 导出 纯 Markdown（默认推荐）/ 纯 PDF / 纯 Word（每篇一个平铺文件）/ 带图片的离线 HTML（可选 PDF/Word），并校验交付。

- 适用：Windows 电脑版微信 4.x 环境下，归档 **任意公开公众号** 的全部历史文章（实测 2014–2026 共 1485 篇的号可全量拿下）。
- 不适用：需要登录才能看的内容；视频号视频/直播下载（视频/分享类文章会被记为 skipped）；批量转载/二次分发（版权归原作者，只建议归档自己有权留存的内容）。

**平台差异**：Windows 支持全部流程（含内存取链接，实测）。macOS 上 `probe` / `fetch-url` / `import` / `fetch --md-only|--pdf-only|--docx-only` 均可用（PDF 自动找 `/Applications` 下的 Chrome/Edge/Chromium；Word 用 `pypandoc-binary`），但 **`harvest_mem.py` 只支持 Windows**（在 macOS 会提示并退出码 2）。macOS 整号链接获取：① 优先让用户提供链接清单（txt/JSON）后 `import`；② 试抓包：`wxarch cert --install` → 在「系统设置 → 网络 → 代理」手动设 HTTP/HTTPS = `127.0.0.1:8899` → `wxarch capture --no-proxy` → 微信 Mac 里打开目标号主页 → 抓到 getmsg 则 `list` → `fetch`，抓不到就回到 ①（微信 Mac 是否放行未实测）。启动脚本：Windows 用 `wxarch.cmd`，macOS 用 `./wxarch.sh` 或 `python3 -m wxarch`。

**路径约定**：加载本技能时给出的 Base directory 记为 `<SKILL>`；下文命令都在**用户当前项目目录**执行（`data/`、`archive/` 会建在当前目录）。需要设置的只有一句：`export PYTHONPATH="<SKILL>/scripts"`。

---

## 触发场景

- 用户贴一个 `mp.weixin.qq.com/s/...` 链接，说「把这个公众号/博主的所有文章下载下来」「导出成 MD」「纯 MD 不要图片」
- 用户给公众号名，要整号历史文章归档 / 备份
- 用户要单篇公众号文章 → Markdown / HTML / PDF
- 用户已有公众号文章链接清单（txt / JSON / 旧下载工具记录），要批量抓正文

---

## 工作流

### Step 0：准备运行环境（一次即可）

```bash
export SKILL="/c/Users/Administrator/.workbuddy/skills/wechat-mp-batch-download"   # 以实际 Base directory 为准
export PYTHONPATH="$SKILL/scripts"
python -c "import httpx, lxml, markdownify, psutil" 2>/dev/null || {
  uv venv .venv --python 3.13
  uv pip install --python .venv/Scripts/python.exe -r "$SKILL/scripts/requirements.txt"
}
python -m wxarch --help | head -5     # 能打印子命令即就绪
```

依赖只有 4 个轻量包：httpx / lxml / markdownify / psutil；若用 `.venv`，下文 `python` 换成 `.venv/Scripts/python.exe`。用 `pip` 装也可以；`mitmproxy` 只有 capture 路线才需要（见 Gotchas-1）。

### Step 1：识别账号（拿 `__biz`）

```bash
python -m wxarch probe "<任一篇文章链接>"
# 标题：… ｜ 公众号：白鸽美育IP孵化 ｜ biz：MjM5NTAzMDYxMQ== ｜ 发布时间：2025-08-26 10:29｜mid=… idx=1
```

- 记下 `biz`（形如 `MjM5NTAzMDYxMQ==`）；`probe --json` 输出机器可读 JSON。
- 用户只给了**公众号名**没有链接：请用户在电脑版微信里搜到该公众号 → 点进主页 → 随便点开一篇文章 → 复制链接发来。
- 只抓这一篇：`python -m wxarch fetch-url "<链接>" --md-only` 即完成，跳过下面步骤。

### Step 2：拿全量文章链接（核心：Windows 内存提取法）

> macOS 用户跳过本步的内存提取（脚本会提示仅 Windows）：直接用 Step 3 的链接清单 `import`，或按上方「平台差异」试 `capture` 抓包路线。以下命令均为 Windows 场景。

为什么不用抓包：新版公众号主页（微信 4.2+）的列表请求**不走系统代理**，`capture` 抓不到凭证（详见 `references/wechat4-notes.md`）。改用已实测可行的内存法：

1. **让用户在电脑版微信里把目标公众号主页翻到底**：微信搜索公众号名 → PC 搜索通常先落到「搜一搜」综合页，需再点结果里的 **「账号」卡片**（卡片上有「公众号 / N篇原创内容」字样）进入真正的主页；也可以从文章页顶部点公众号名进入。然后翻页直到页面底部出现 **「已无更多消息」**。别用鼠标滚轮一点点拖（慢且容易中途停住）——用 PageDown：
   ```bash
   python "$SKILL/scripts/harvest_stats_ui.py" --biz "<biz>" --out stats_ui.json --max-steps 400
   ```
   这个脚本用 PageDown 快速翻页，顺带采集每篇的「阅读 X 赞 Y」（见 Step 4 的互动数据说明），看到「已无更多消息」会自己停。没看到这句话就还没到底，此时取到的链接会不全（实测中途 1045 篇、滑到底 1485 篇）。
2. 页面保持打开、别关，立即运行：

```bash
python "$SKILL/scripts/harvest_mem.py" --biz "<biz>" --out links.txt
# 内存里扫到原始链接 2676 条 → 有效文章 1485 篇（14.7s）
# 已写入：links.txt
```

- 用 64 位 Python；会扫描微信内置浏览器进程内存，约 10~20 秒。应输出「有效文章 N 篇」。
- `N=0` 时依次排查：页面是否已关闭/切走（重新滑到底再跑）；`--biz` 是否与 probe 一致；Python 是否 32 位。
- `N<10` 但主页有很多文章：说明列表还没被加载（内存里只有用户打开过的那几篇），**必须重新进主页滑到底再跑**。实测同一账号从 2 条 → 滑到底后 234 条。
- 用户已有链接清单：跳过本步，直接 Step 3（`links.txt` 一行一条链接，或 JSON 列表，或旧下载工具记录 JSON 都行）。

### Step 3：导入链接清单并确认总数

```bash
python -m wxarch import links.txt
# 文件格式：纯文本链接；链接 1485 条 → 可导入 1485 篇（新增 1485，已存在 0）…
python -m wxarch status
# 白鸽美育IP孵化  biz=MjM5NTAzMDYxMQ==
#   文章 1485 篇（new 1485）｜列表 offset=0｜目录 archive/白鸽美育IP孵化_MDYxMQ
```

把总数告诉用户，和用户核对是否符合预期。注意：**主页写的「N篇原创内容」不是列表总数**——「全部」tab 还含贴图/视频/次条，内存提取数可能略多（实测某号：主页写 216 篇原创、UIA 可见 223 个标题、内存提取 234 条链接），这属正常，不代表出错；完整性以页面底部出现「已无更多消息」为准。

### Step 4：批量抓取

**纯 Markdown（默认，最常用）**：

```bash
python -m wxarch fetch --biz "<biz>" --md-only --workers 6 --delay 0.5 --pause-every 0
```

- 1000+ 篇约 10~15 分钟（实测 6 并发 + 0.5s 间隔 ≈ 2 篇/秒，全程未触发风控）。用后台任务运行并把输出写日志文件；隔 1~2 分钟看一次 `status` 或 `archive/<号名>_<biz后缀>/` 文件数即可，不要空等。
- **纯 PDF（每篇一个平铺 .pdf，图片内嵌，适合用户说「保存成 PDF」）**：

```bash
python -m wxarch fetch --biz "<biz>" --pdf-only --workers 4 --delay 0.3 --pause-every 0
```

  走本机 Edge/Chrome 无头打印，每个 PDF 启动一次浏览器，实测约 15 秒/篇，4 并发 ≈ 3~4 篇/分钟（183 篇约 10 分钟；1000+ 篇要 4~5 小时、占 10GB+ 磁盘——先跟用户确认）。先确认 `archive/<号名>_<biz后缀>/` 所在磁盘余量（约 10MB/篇）。
- **纯 Word（每篇一个平铺 .docx，图片内嵌，适合用户说「导出 Word / word 格式」）**：

```bash
pip install -r "$SKILL/requirements-word.txt"     # pypandoc-binary，自带 pandoc 可执行文件（只需装一次）
python -m wxarch fetch --biz "<biz>" --docx-only --workers 6 --delay 0.4 --pause-every 0
```

  用 pandoc 转换（PATH 里没有 pandoc 时自动用 pypandoc 自带的），速度快：实测 6 并发受网络带宽限制约 2~3 篇/分钟（182 篇约 10 分钟），每篇 .docx 约 3~7MB；可与同名 `.pdf` 并存在同一目录（重置状态后重抓即可，见 Gotcha 10）。
- **想要的不是纯 MD / 纯 PDF / 纯 Word**（要 HTML+本地图片 / 多格式同时保留）：去掉 `--md-only` / `--pdf-only` / `--docx-only`；可加 `--pdf`（另存 index.pdf）、`--docx`（另存 index.docx）、`--no-raw`（不存 4MB 原始 HTML）。
- 中途被停/中断：**重跑同一条命令**自动续抓；`--retry-failed` 重试 failed；`skipped` 是视频/分享类没有图文正文的，不用管。

### Step 5：校验与交付

```bash
python -m wxarch status
ls "archive/<号名>_<biz后缀>"/*.md | wc -l    # 纯 MD 模式下文件数应 == done 数
```

- `done` 数 == 磁盘 md 文件数；`failed` 应为 0（不是 0 就 `--retry-failed` 再跑一次）；`skipped` 数量写进汇报并说明原因（视频/分享页没有图文正文，其 error 字段带 og:title 标题，可列出具体篇名）。
- **互动数据**：`articles` 表已含 `read_num` / `like_num` / `comment_num` / `share_num` / `reward_num` / `old_like_num` / `collect_num` / `ip_location` / `follower_num` / `is_original`，由 `extract.py` 从文章页 `var xxx = "123" * 1` 与 `window.cgiDataNew.user_info.appmsg_bar_data` 提取。**匿名 HTTP 抓取时这些变量通常为空，这是正常现象，不是 bug**；真实数值需要微信会话参数。实用替代：微信主页开着时跑 `python "$SKILL/scripts/harvest_stats_ui.py" --biz "<biz>" --out stats_ui.json --fill-db`——PageDown 翻页 + UIA 读 `article-item.Name` 里的「阅读 X 赞 Y」，采完自动按标题 join 回填 `read_num` / `like_num`（输出会报「未匹配 N 篇」，标题对不上的文章会被跳过）。`--fill-db` 依赖项目的 `.venv`（`from wxarch import db`），在系统 Python 下跑就用 `--out` 先存 JSON，回填交给 `.venv` 里的 Python 再执行一次。
- 打 zip 交付（没有 `zip` 命令就用 python zipfile / PowerShell Compress-Archive）；抽检 1~2 篇：文首有 `# 标题`、`- 公众号：`、`- 发布时间：`、`- 原文链接：`，正文里没有 `![`。
- 最终汇报：公众号名、文章总数（done / skipped）、时间跨度（最早/最晚文件名）、产物目录与 zip 路径。

---

## 输出格式

纯 MD 模式：`archive/<号名>_<biz后缀>/<YYYY-MM-DD_HHMM>_<标题>.md` 平铺（无子目录 / 无图片 / 无 HTML），同一推送的次条自动加 `_idx` 后缀防重名：

```
archive/xxxx_MDYxMQ/
  2014-04-14_1237_小荷才露尖尖角----白鸽美术微信第一季.md
  …
  2026-12-17_1330_内容90分、资源4000人，为什么高客单还没跑通？.md
```

单个 md 文件开头（正文里的图片语法已剔除）：

```markdown
# 内容90分、资源4000人，为什么高客单还没跑通？

- 公众号：xxxxxx
- 作者：xxxxxx
- 发布时间：2026-12-17 13:30
- 原文链接：https://mp.weixin.qq.com/s?__biz=MjM5NTAzMDYxMQ==&mid=2653583386&idx=1&sn=…

---

关注“白鸽美育IP孵化”和1000家美育机构一起升级高客单
…
```

纯 PDF 模式（`--pdf-only`）：`archive/<号名>_<biz后缀>/<YYYY-MM-DD_HHMM>_<标题>.pdf` 平铺，每篇一个 PDF（文内图片已内嵌）；渲染用的 HTML+图片在系统临时目录生成、打完即删；次条同样加 `_idx`。

纯 Word 模式（`--docx-only`）：`archive/<号名>_<biz后缀>/<YYYY-MM-DD_HHMM>_<标题>.docx` 平铺，每篇一个 Word（图片内嵌；标题为 Heading 样式）；临时 HTML+图片转完即删；次条同样加 `_idx`。

非纯 MD 模式：`archive/<号名>_<biz后缀>/<YYYY-MM-DD_HHMM>_<标题>/` 内含 `index.html`（脚本已清、图片指向 `images/`）、`index.md`、`raw.html`、`meta.json`、`images/001.jpg…`、可选 `index.pdf` / `index.docx`。完整命令与参数见 `references/cli-reference.md`。

---

## Gotchas

1. **别再默认走 `wxarch capture` 抓包路线**：微信 4.2.1.11 新版公众号主页是 SPA，`mp.weixin.qq.com` 请求不走系统代理（调试日志里同机 `res.wx.qq.com` 等都能抓到，唯独它 0 条）——`capture`/`list`/`creds` 只在微信 3.9.x 老版内置浏览器才可能有效。当前版本用 Step 2 的内存提取法。
2. **「正在加载…」≠ 到底，必须滑到「已无更多消息」**：列表是虚拟列表、分页加载。没到底就先别扫，扫了会少文章。
3. **长链接必须带 `chksm`**：`/s?__biz=…&mid=…&idx=…&sn=…` 不带 `chksm` 现在会被 302 到 `/mp/wappoc_appmsgcaptcha` 验证页（工具判 blocked）；带 `chksm` 的长链或 `/s/<token>` 短链都能正常抓。`harvest_mem.py` 只输出带 chksm 的链接，别自己把参数截掉。
4. **内存提取要在页面还开着时立刻做**：页面关闭 / 切换 / 微信退出后内存回收就扫不到了；同一台机同时开着别的公众号主页时，务必带 `--biz` 过滤。
5. **别把并发开太猛**：`--workers 6 --delay 0.5` 已实测稳定（~2 篇/秒，1400 篇无损）；若连续 3 篇被验证页拦，工具会自动停并保留 `new`，等 30 分钟或降到 `--workers 3 --delay 1.5` 再跑。单篇验证页是坏链接：工具重试一次后记 `failed` 继续，最后 `--retry-failed` 处理。
6. **同一次推送的主条 / 次条**可能同时间、标题前 50 字相同：`--md-only` 文件名的次条已自动加 `_2` 等 `_idx` 后缀；校验用「done 数 == 文件数」，不要手工按标题去重。
7. **代理软件会打架**：Clash Verge 等会每 ~16 秒把系统代理写回 7897（若还要试 `capture`，先退出 Clash 的“系统代理”，或循环 `wxarch proxy on --port 8899`，结束 `wxarch proxy off` 还原）。当前主流程不碰系统代理，正常不受影响。
8. **合规与隐私**：只归档自己有权留存的内容；`data/wxarch.db`、`archive/`、`links.txt`（含带 chksm 的链接）不要提交到公开仓库（仓库 `.gitignore` 已排除前两者，`links.txt` 要自己注意）。
9. **`--pdf-only` / `--pdf` 慢且吃磁盘**：每个 PDF 都要起一次本机 Edge/Chrome 无头实例（约 15 秒/篇，10MB 左右/篇）；找不到 Edge/Chrome 会直接失败。并发用 `--workers 3~4` 即可，别再高；1000+ 篇的号先确认磁盘与耗时（4~5 小时 / 10GB+），必要时先抓纯 MD。`--md-only` 与 `--pdf-only` 同时传时以 md-only 为准。
10. **`--docx-only` 需要 pandoc**：没装 pandoc 时先 `pip install -r "$SKILL/requirements-word.txt"`（`pypandoc-binary` 自带可执行文件，代码会自动找到）；也可用 `WXARCH_PANDOC` 指定路径。想给已抓过 PDF 的号再补一份 Word：先把该号 `done` 的文章重置为 `new`（`UPDATE articles SET status='new', error=NULL, dir=NULL WHERE biz='…' AND status='done'`），再跑 `fetch --docx-only`——旧 PDF 文件不会被动，同名 `.docx` 与 `.pdf` 并存在同一目录，最后把 DB 里的 dir 指回 docx 即可（重抓后自动）。
11. **互动数字为空别当 bug**：匿名 HTTP 抓文章页时 `read_num/like_num/appmsg_bar_data` 基本都是空字符串/空对象；要真实数值得有微信会话参数（竞品也靠这个）。实用替代：主页开着时跑 `harvest_stats_ui.py`（PageDown 翻页 + UIA 取数），`--fill-db` 按标题回填 `read_num/like_num`；该脚本仅 Windows，需 `uiautomation`/`pyautogui`。
