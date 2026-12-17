# 微信 4.x 实测记录与排障（2026-12-17）

环境：Windows，电脑版微信 **4.2.1.11**（`Weixin.exe` + `WeChatAppEx.exe` RadiumWMPF 内置浏览器），新版公众号主页（SPA，XWeb/XWorker）。

## 1. 为什么 `wxarch capture` 在微信 4.2+ 上抓不到凭证

- `capture` 原理：把系统代理切到本机 mitmproxy（127.0.0.1:8899，用 `~/.mitmproxy` 的根证书；本机该证书已在 CurrentUser\\Root 与 LocalMachine\\Root 受信任），截 `mp.weixin.qq.com/mp/profile_ext?action=getmsg&...&key=...` 的请求参数（key/uin/pass_ticket/appmsg_token/...），之后用 `list` 自己翻页。
- 实测：`WXARCH_DEBUG=1 wxarch capture` 运行期间，在微信内置浏览器里打开目标公众号主页、F5 刷新、连续下滑加载，mitmproxy 日志里有 `res.wx.qq.com`、`search.wxqcloud.qq.com`、`ima.qq.com` 等流量，**`mp.weixin.qq.com` 一条都没有**（旧版「公众号主页」页面的 HTML/接口也不再走系统代理；新版主页由原生/XWorker 侧取数）。页面照常显示，所以不是证书问题。
- 结论：`capture → list → creds` 这套只在微信 3.9.x 老版内置浏览器才可能有效；4.2+ 直接用「内存提取法」（`scripts/harvest_mem.py`）。
- 如果还要在别处试 `capture`：Clash Verge 等接管系统代理的软件会每 ~16 秒把 `ProxyServer` 从 8899 写回 7897（实测 18 秒内回写）。要先关掉 Clash 的“系统代理”，或另起循环反复 `wxarch proxy on --port 8899`；结束务必 `wxarch proxy off` 还原备份。

## 2. 链接与验证页规律（curl / httpx 实测）

| 链接形态 | 结果 |
|---|---|
| 短链 `https://mp.weixin.qq.com/s/<token>` | 200，4MB 页面，`#js_content` 正常（页面 95% 是 `<script>`，正文 HTML 清洗后 ~120KB） |
| 长链 `…/s?__biz=…&mid=…&idx=…&sn=…`（**不带** chksm） | 302 → `https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=…&target_url=…`，页面是「环境异常」验证页 |
| 长链 **带** `chksm=…`（可带 `&scene=126&sessionid=…`） | 200 正常，正文可提取 |
| 长链 + 手机 WeChat UA / 带 Referer / 加 scene | 仍然 302 验证页 |

- 验证页特征：最终 URL 含 `wappoc` / `appmsgcaptcha`；HTML 里 JS 渲染的正文不含「环境异常」字样，所以 `fetch_html` 靠 **最终 URL** 判定 blocked，`extract._classify_missing_page` 另用 `appmsgcaptcha` / `/mp/wappoc` / `secitptpage/verify` 以及「当前环境异常」等文字兜底。
- 文章不可见时页面文字：「该内容已被发布者删除」「此内容因违规无法查看」「该公众号已迁移」等 → `deleted`。
- 视频/分享类（没有图文正文）：页面有 `share_content_page` / `js_video`、`og:title` 有标题但无 `#js_content` → `unsupported` → 状态记 `skipped`。

## 3. 内存提取法（harvest_mem.py）细节

- 微信在 `/mp/profile_ext?action=home&__biz=…` 主页里加载的每篇文章对象，带完整链接（形如 `http://mp.weixin.qq.com/s?__biz=…&mid=…&idx=…&sn=…&chksm=…&scene=126&sessionid=…`），留在 `WeChatAppEx.exe` 渲染/网络进程的可读内存里。
- 做法：用 `ReadProcessMemory` 遍历 WeChatAppEx / Weixin 进程可读内存，正则抓 `https?://mp.weixin.qq.com/s?...`，解析 query 并按格式校验：`mid` 8~12 位数字、`idx` 1~2 位、`sn` 32 位 hex、`chksm` 32~80 位 hex；按 `(mid, idx)` 去重、优先留带 chksm 的，按 mid 倒序输出。
- 实测一次扫描（约 14 个进程、合计 ~5GB 内存）耗时 ~15 秒；同一账号在内存里有同一篇的多个 sessionid 副本 + 别的账号链接 + 少量脏数据，都要过滤。
- **必须等列表滑到底**：中途（还在「正在加载…」时）扫到 1045 篇；继续下滑到出现「已无更多消息」后重扫得到 1485 篇（2014-04-14 ~ 2026-12-17）。
- 内存法依赖页面/进程还活着：页面关闭或微信退出后内存被回收；若中途页面切到别的公众号主页，记得带 `--biz` 过滤。
- 顺带发现：同一环境下微信内置浏览器 `History`（`%APPDATA%\Tencent\xwechat\radium\web\profiles\multitab_*\History`）只记录**打开过**的文章，不记录列表，所以别指望从历史库拿全量；UIA 树里的文章按钮只暴露标题、不含 URL。

## 4. 批量抓取实测数据

- 目标号：白鸽美育IP孵化（biz `MjM5NTAzMDYxMQ==`），1485 篇。
- 抓取参数：`--md-only --workers 6 --delay 0.5 --pause-every 0 --biz …`，约 2 篇/秒，1400 余篇约 12 分钟；期间 0 次整体风控。
- 过程中出现 1 次单篇验证页拦截（约第 65 篇）：旧逻辑会整批停；现在逻辑是「等 8 秒重试一次 → 仍被拦则记 failed 并继续，连续 3 篇才当整体风控停」。后经 `--retry-failed` 发现那篇实际是视频分享页 → skipped。
- 105 次/秒级别的并发没试过，别乱调；如遇连续验证页就停 30 分钟或降并发。
- 2 篇视频分享页最初判 failed（`页面里没有找到正文节点 #js_content`），加入 `share_content_page/js_video` 识别后重试记为 skipped；最终 1485 = done 1475 + skipped 10。
- 文件重名：同一推送的 idx=1 与 idx=2 同日期时间、标题前 50 字相同 → 原先后写覆盖前者（1475 done 只有 1473 个文件）；现在 `--md-only` 对 `idx != "1"` 的文件名追加 `_{idx}`，并在目标文件名已存在且内容不是同一篇（`mid+idx` 对不上）时再追加 `_{mid}` 兜底；修后重抓冲突的 2 组，`done` 数 == 文件数。

## 5. 后续实战新增问题与修复（来妈海外游学，2026-12-17）

- **搜一搜中间页**：PC 微信搜索公众号名，下拉结果点进去打开的是「XX - 搜一搜」聚合页（全部/账号/文章/视频 tab），不是公众号主页；要点结果里的**账号卡片**（显示「公众号 / N篇原创内容」）才进入主页。只按窗口标题判断会误把搜一搜当主页。
- **同一窗口多标签**：搜一搜页和公众号主页是同一个 `Chrome_WidgetWin_0` 里的两个标签，UIA 文档树跟着当前标签变；滚动/统计脚本要按「文档里有 article-item 按钮 / 底部文本」识别当前页，不要只按窗口句柄盲滚。
- **内存提取数量的差异**：首次 `harvest_mem.py` 只拿到 2 条（用户只打开过 2 篇文章，公众号列表从未加载）；滑到底后同样命令拿到 234 条。主页写「216篇原创内容」、UIA 扫到 223 个带标题的 article-item、内存 234 条 —— 原创数只算声明原创的图文，全部 tab 含贴图/视频/次条，UIA 又只暴露有标题的按钮；三者不同属正常。完整性用「已无更多消息」判断，不要用原创数硬卡。
- 结论均已回写 `SKILL.md` Step 2 / Step 3 的排障规则。
- **skipped 条目没标题**：链接清单导入时标题为空，视频/分享页没有 `#js_content`，旧逻辑只记「视频/分享类内容，没有图文正文」，汇报时无法说明是哪几篇。修复：`_classify_missing_page` 对 unsupported 页读 `<meta property="og:title">` 并写进 error；`probe <该链接>` 会打印「失败：视频/分享类内容，没有图文正文（真实标题）」。已用 50 个单元测试 + 一个真实 skipped URL 验证，并回填了本轮 11 篇的标题。

## 7. 互动数据层（2026-12-17 品牌星球案例）

- 文章页真正有 `var read_num = "123" * 1` / `var like_num = "" * 1` / `var reward_total_count = ...`，以及新版 `window.cgiDataNew.user_info.appmsg_bar_data = {}`。**匿名 HTTP 抓取时基本全为空**，因为阅读数属于微信登录态数据；竞品的“完整互动数据”也要求先在微信打开文章取得有效阅读参数。
- 实现：`db.INTERACTION_FIELDS` 定义 10 个字段，connect() 自动 `ALTER TABLE` 迁移老库；`extract._parse_interaction()` 先读 JS 变量、再用 `appmsg_bar_data` 覆盖；空字符串**不写 0**（保留 NULL）；`pipeline._mark_done()` 调 `db.set_interaction()` 只更新非 None 字段。
- 替代取数：公众号主页的 UIA `article-item` 按钮名本身就带「阅读 698 赞 10」，下滑时按 `阅读\s*([\d.]+万?)\s*赞\s*([\d.]+万?)` 解析并按标题存一份 JSON，导出后用 `db.set_interaction` 按标题回填即可拿到真实阅读/点赞（本轮 3225 篇大号实测可行）。
- 结论已同步到 SKILL.md Step 5 与 Gotcha 11。

## 6. 其它备选路线（未内置为命令）

- **公众平台后台**（需用户自己的公众号扫码登录）：`searchbiz` 找 fakeid → `appmsg?action=list_ex` 分页拿 `app_msg_list`（title/link/create_time）→ `import`。注意仍要确认返回的链接形态（带 chksm 或短链）能否抓取。未在本次实测。
- **已有链接清单**：`wxarch import <file>` 支持纯文本（自动识别里面的 URL / 短链会被跳过）、JSON 列表 `[{"url","title","publish_ts"}]`、旧下载工具「下载记录」`{"articles": {url: {...}}}`。
- **付费数据 API**：拿到短链清单后同样 `import` + `fetch`。
- 单篇任意文章：`wxarch fetch-url <url>`（短链最稳）。
