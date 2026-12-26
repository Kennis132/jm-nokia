# JM Nokia

面向 Nokia 220 4G（S30+ / Opera Mini 4.4.x）的 JM 漫画只读浏览器。服务端把页面渲染成适合 234 px 窄屏的纯 HTML，网页端不使用 JavaScript；支持本地目录和在线 JM 两种来源。

> 仅供个人学习、技术验证与已获授权内容的使用。请遵守所在地区法律法规及网站使用条款，不要传播未授权内容。

## 功能

- **本地来源**：内置原创样例《纸上远行》（`JM101`）；也可以导入自己的图片目录，按编号、标题、作者或标签检索。
- **在线 JM 来源**：通过 jmcomic 2.7.17 读取编号、关键词、标签和作者；复用同一结果页，每页 8 条。
- **封面**：在线搜索结果、作品预览页、收藏夹和观看历史都显示同源封面；封面在服务端校验后转为 JPEG，内存缓存 1 小时、最多 64 项、24 MiB，不生成缩略图。
- **连续阅读**：默认单列直线瀑布流，每页整图缩到最多 220 px 宽、不切段；每 100 页分块，可切换「试用较大图」（在线）或「试用原图」（本地）。
- **网页账号**：在线模式可在网页内登录/退出；凭证只保存在服务进程内存，登录后可读取只读的收藏夹和观看历史（各 20 条/页）。收藏夹支持按文件夹筛选，两处列表都显示封面预览。
- **传输边界**：仅 HTTPS 公网地址，证书和重定向逐跳校验；元数据上限 2 MiB、图片上限 8 MiB；单次请求超时 8 秒、额外重试 1 次；8 个并发处理槽、25 秒连接截止计时器。
- **命令行工具**：`tools/import_catalog.py` 从图片目录生成离线目录；`tools/download.py` 按作品下载图片并支持续传。
- **自动验收**：34 项回环自检，账号与传输测试使用模拟客户端/会话，不连接真实账号接口。

## 依赖

需要 Python 3.10+；本仓库开发和测试环境为 Python 3.13.14。

在线能力基于 [JMComic-Crawler-Python](https://github.com/hect0x7/JMComic-Crawler-Python) 及其 PyPI 发行包 `jmcomic`。按照该项目的 `pyproject.toml` / `setup.py`，jmcomic 的运行时依赖为：

- `curl-cffi>=0.11.2`（本仓库固定为 0.17.1）
- `Pillow`
- `pycryptodome`
- `PyYAML`

本仓库使用 `jmcomic==2.7.17`，不启用其 `plugins` 可选扩展。`requirements.txt` 已列出应用和 jmcomic 的全部运行依赖。安装：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` 中 `Pillow` 的下限为 13.0.0；离线本地版同样需要 Pillow。

## 快速开始

在 `jm-nokia` 目录执行（Windows PowerShell 示例）：

```powershell
# 本地模式：内置样例 + 可选 --catalog
.\.venv\Scripts\python.exe -B src/app.py

# 在线模式
.\.venv\Scripts\python.exe -B src/app.py --online

# 指定在线 API 域名（可重复）
.\.venv\Scripts\python.exe -B src/app.py --online --jm-domain "https://your-jm-api-domain"
```

浏览器打开 <http://127.0.0.1:8800/>。`Ctrl+C` 停止前台服务。

可选参数：

- `--port 8800`：更换本机端口。
- `--catalog path/to/catalog.json`：使用本地目录文件，不能和 `--online` 同时使用。
- `--jm-domain URL`：仅在线模式，可重复。

## 在线使用

在线模式保持本机回环服务，页面里的搜索、作品、章节、封面和图片都经由本机服务转发：

- 关键词或编号搜索：`/search?q=...`，每页 8 条。
- 按标签搜索：`/search?tag=<URL 编码标签>`，标签最多 80 字。
- 按作者搜索：`/search?author=<URL 编码作者>`，作者最多 80 字。
- 同时提交多个搜索条件返回 400；标签和作者查询不做编号直达。

### 网页登录、收藏夹与观看历史

1. 打开首页，点击“登录 JM 账号”，或在 `/login` 输入账号和密码。
2. 登录成功后显示“收藏夹”“历史记录”入口。未登录访问 `/favorites` 或 `/history` 会 302 到登录页，并保留站内目标。
3. 登录态通过 `jm_session` Cookie 保持：HttpOnly、SameSite=Strict、Path=/、Max-Age 8 小时；服务端只保留一个活动会话，重新登录会使旧会话失效。
4. 退出会清理服务端会话和内存凭证，并让浏览器 Cookie 过期。凭证不写入页面、日志或磁盘；服务重启后需要重新登录。
5. 收藏夹数据来自 `favorite_folder(page=..., folder_id=...)`（上游 `GET /favorite`），每页 20 条，可用 `folder=<FID>` 筛选；观看历史来自 `watch_list(page=...)`（上游 `GET /watch_list`），每页 20 条。

登录失败、缺少表单字段或非同源 POST 分别返回 401、400、403；本地模式不提供账号入口（404）。真实账号登录和真实收藏夹/历史接口尚未使用真实凭证验收。

### 阅读页

- `GET /work?id=<作品ID>`：作品预览，在线作品显示 220 px 宽同源封面；作者和标签逐项链接到对应搜索结果。
- `GET /read?id=<作品ID>&c=<章节>`：单列瀑布流，整章节按 100 页分块，可用 `p` 跳转。
- 默认图片来自 `/image?...&m=flow`；较大的 `m=original` 图片保持原尺寸并去扰。旧的 `m=small` 分段接口仅保留给直接图片请求。
- 图片失败时返回占位图，不跳转到上游；同源 `/cover?id=<作品ID>` 提供封面的磁盘无关内存缓存。

## 命令行工具

### 下载单个作品

```powershell
.\.venv\Scripts\python.exe -B tools/download.py jm350234
```

默认写入 `data/images/350234/`，作品内每章一个子目录，页文件按 `001.jpg` 顺序编号。已有非空页默认跳过，可重复运行续传。选项包括 `--force`、`--out`、`--jm-domain`、`--timeout`、`--retry-times`。下载不打开或显示图片内容，也不自动整章预取。下载的图片不随仓库提交。

### 从图片目录生成离线目录

```powershell
.\.venv\Scripts\python.exe -B tools/import_catalog.py "D:/Comics/MyComic" --id 201
.\.venv\Scripts\python.exe -B src/app.py --catalog "D:/Comics/MyComic/catalog.json"
```

导入工具只扫描根目录和一级子目录，根目录图片归为“正文”，一级子目录各算一章；仅收录 `.jpg`、`.jpeg`、`.png`，只使用 Python 标准库，不联网，不修改原图。

## 路由速查

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 首页、搜索表单、登录/账号入口 |
| POST | `/search` | 搜索表单提交，302 到搜索 GET |
| GET | `/search?q=...` | 关键词或编号搜索 |
| GET | `/search?tag=...` | 在线按标签搜索 |
| GET | `/search?author=...` | 在线按作者搜索 |
| GET | `/work?id=...` | 作品预览与章节 |
| GET | `/read?id=...&c=...` | 瀑布流阅读页 |
| GET | `/image?...` | 同源按页图片 |
| GET | `/cover?id=...` | 同源封面 |
| GET/POST | `/login` | 网页登录表单与提交 |
| POST | `/logout` | 退出登录 |
| GET | `/favorites?p=...&folder=...` | 收藏夹 |
| GET | `/history?p=...` | 观看历史 |

## 测试

在 `jm-nokia` 目录执行：

```powershell
.\.venv\Scripts\python.exe -B tools/selftest.py
```

当前 34 项全部通过（本地 12、在线 10、传输 4、下载 1、账号 7；约 1.9 秒）。测试使用模拟来源/客户端，不访问真实账号接口、不下载真实图片；其中包含网页登录、会话 Cookie、收藏夹/历史分页、封面预览、瀑布流分页、8 路图片并发和图片格式校验等回归。

## 已知边界

- 服务只监听 `127.0.0.1`，默认端口 8800，不提供远程访问或隧道；不要将其反向代理到公网。
- 网页登录是登录上游 JM 账号，不保护本机服务本身；本机浏览器与会话 Cookie 需自行保护。
- 真实关键词搜索、真实账号登录/收藏夹/历史记录、真实上游稳定性、Opera Mini 转码效果和 Nokia 220 4G 真机显示均未完整验收。
- 页面为纯服务端渲染，URL 和查询参数按 UTF-8 编码；页面图片可能被终端浏览器或中间代理再次压缩。
- 下载和离线目录内容的版权、使用范围由使用者自行负责；`data/images/` 下的下载图片和本地目录文件不会提交到仓库。

## 项目结构

```text
jm-nokia/
├─ src/
│  ├─ app.py          # 本机 HTTP 服务、路由和零 JS 页面
│  ├─ catalog.py      # 本地目录、检索和样例
│  ├─ images.py       # 图片检查、缩放、分段与整页瀑布图
│  ├─ jm_net.py       # 受限 HTTPS 传输和 jmcomic 客户端
│  └─ jm_source.py    # 在线来源、搜索、登录、收藏夹和历史
├─ tools/
│  ├─ selftest.py     # 34 项回环自检
│  ├─ download.py     # 单作品下载
│  └─ import_catalog.py
├─ docs/
│  ├─ plan.md         # 实施计划与边界
│  └─ summary.md      # 交付、运行和验收说明
├─ data/images/       # 下载图片目录（只保留 .gitkeep）
├─ requirements.txt
└─ README.md
```

## 致谢

在线访问使用 [JMComic-Crawler-Python](https://github.com/hect0x7/JMComic-Crawler-Python)（`jmcomic` 2.7.17），运行时依赖以该仓库清单为准。接口和字段的核对依据其官方文档 <https://jmcomic.readthedocs.io/zh-cn/latest/> 和已安装的 2.7.17 源码。

仓库地址：<https://github.com/Kennis132/jm-nokia>
