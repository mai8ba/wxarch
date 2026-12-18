# wxarch 回归测试

全部测试放在本目录，不依赖系统临时目录里保存的测试文件（运行时临时目录只用完即删）。本地资料库用例另覆盖旧库迁移、文件冲突保护和多种输入格式。
运行方式（在项目根 `wxarch/` 下，用项目虚拟环境）：

```bash
.venv/Scripts/python.exe tests/test_urls.py
.venv/Scripts/python.exe tests/test_getmsg.py
.venv/Scripts/python.exe tests/test_extract.py
.venv/Scripts/python.exe tests/test_pipeline.py
.venv/Scripts/python.exe tests/test_cli.py
# 或一次跑完：
.venv/Scripts/python.exe -m unittest discover -s tests -p "test_*.py" -v
```

运行完整的 Excel、Word 用例请先在测试环境安装 `python -m pip install -r requirements-excel.txt python-docx`。未安装这些可选依赖时对应测试会跳过。

| 文件 | 覆盖内容 | 联网 |
|---|---|---|
| test_urls.py | 文章链接解析（长链/短链/HTML 实体/#rd）、canonical URL、文件名清理、biz 后缀 | 否 |
| test_getmsg.py | getmsg 分页解析（主条 + 次条 + 图片消息跳过）、频率限制与报错、offset 断点续翻、翻到底停止 | 否（mock client） |
| test_extract.py | 真实结构样例页的元数据/图片/data URI/iframe 视频/脚本与事件属性清理、Markdown 生成、风控页/验证页/已删除页/视频分享页识别（含 og:title 标题补全） | 否 |
| test_pipeline.py | 单篇归档落盘（HTML/MD/meta/图片）、纯 MD 模式（平铺 .md 无图）、纯 PDF 模式（临时目录渲染、只留 .pdf、失败记 failed）、纯 Word 模式（只留 .docx）、图片失败回退外链、已删除不入库、验证页单篇重试记 failed / 连续 3 篇停抓、视频页 skipped、并发 worker 路径 | 否（mock client；PDF/Word 用 mock） |
| test_db.py | 互动数据字段老库增量迁移（不丢数据）、set_interaction 只覆盖非 None 字段 | 否 |
| test_platform.py | macOS 兼容性：非 Windows 下 proxy 报提示不崩、macOS 浏览器路径发现、证书导入命令构造、harvest_mem 平台守卫 | 否（mock platform） |
| test_import.py | 链接清单导入：旧工具下载记录 JSON、纯文本（含短链跳过）、JSON 列表、去重与增量、重复导入时刷新未归档文章的 URL（如补 chksm） | 否 |
| test_cli.py | `--help`、`creds set/list`、`fetch-url` 端到端（本机 HTTP 服务）、`status`、无凭证报错 | 仅本机回环 |
| test_library.py | 本地归档读取、跨号查询、日期及阅读阈值、选单、分段表格、增量导出和重名保护 | 否 |
| test_tasks.py | 同号筛选、对账、导出文件兼容、任务快照、暂停、补失败和图形入口的数据处理 | 否 |

fixtures/
- `getmsg_page1.json` / `getmsg_page2.json`：getmsg 两页响应样例（覆盖 general_msg_list 为对象与字符串两种形态、次条、图片消息、&amp; 转义、#rd）。
- `sample_article.html`：带 `#js_content`、懒加载 `data-src`、data URI 图片、视频 iframe、内联脚本与事件属性的样例文章页。
