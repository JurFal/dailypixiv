# Daily Pixiv

自动化抓取你所关注 Pixiv 画师在过去 24 小时内发布的**全年龄向**最新插画/漫画，进行本地防盗链下载与 WebP 压缩，保留最近 7 天滚动缓存，并通过 GitHub Actions 自动生成并部署纯静态网页到 [`https://JurFal.github.io/dailypixiv/`](https://JurFal.github.io/dailypixiv/)。

---

## 核心特性

- **严格全年龄向过滤与 SL 延迟校准**：强制要求 `visible == True`、`type in {"illust", "manga"}`（排除小说、动图等）、`x_restrict == 0`、`sanity_level <= 2`，并过滤标签（含日文原标签与翻译标签）中包含 `R-18` / `R-18G` / `R18` / `R18G` 的作品；同时通过 2 小时沉淀窗口、逐条 `illust_detail` 实时复核及 `audit_sanity.py` 定期巡检，防止刚上传时 SL 尚未更新的作品漏网或滞留。
- **指定账号剔除**：支持按用户 ID、画师昵称或账号名剔除指定账号内容，默认屏蔽官方账号 **pixiv事務局**（“pixiv事务局”，用户 ID `11`）。
- **关注画师 24 小时新作去重**：同时拉取 `public` 与 `private` 关注流，按作品 ID 去重；多图作品自动抓取首图并保留总页数。
- **防盗链下载与 WebP 压缩**：下载请求头固定携带 `Referer: https://www.pixiv.net/`；使用 Pillow 统一等比缩放（最大宽度 `1200px`，不放大）并压缩为 `.webp`（画质 `80`），按北京时间日期存放在 `dist/images/YYYY-MM-DD/`。
- **7 天自动滚动清理**：每次运行自动删除超过 7 天的日期图片目录、孤立图片及过期 JSON 记录。
- **零依赖纯静态前端**：纯 HTML / CSS / 原生 JS，支持响应式瀑布流、近 7 日日期切换、标题/画师/标签搜索、画师筛选、明暗主题切换、Lightbox 放大预览与键盘翻页，并附带清晰可点击的 **“查看 Pixiv 原图”** 外链。
- **零仓库历史膨胀**：历史 7 天图片与元数据持久化在孤儿分支 `pages-data` 的单次覆盖提交中，不会在 `main` 分支产生冗长的二进制 Git 历史。
- **Token 安全保护**：`PIXIV_REFRESH_TOKEN` 仅通过环境变量 / GitHub Secrets 读取，代码内设有脱敏函数防止任何异常日志意外打印 Token。

---

## 目录结构

```text
pixiv-daily/
├── .github/
│   └── workflows/
│       ├── audit-sanity.yml    # 定时巡检已缓存作品 sanity_level 变化并清理
│       └── daily.yml           # 每日定时审计、抓取 + Pages 自动部署工作流
├── config/
│   └── excluded_users.json     # 指定剔除的 Pixiv 账号配置（默认剔除 pixiv事務局）
├── .gitignore
├── requirements.txt            # Python 依赖 (pixivpy3, Pillow, requests)
├── README.md
├── scripts/
│   ├── audit_sanity.py         # sanity_level 实时监测与历史缓存清洗脚本
│   ├── fetch_pixiv.py          # 抓取、全年龄过滤、WebP 压缩、7 天清理与 --mock 模式
│   └── generate_site.py        # 静态网页生成脚本 (dist/index.html)
├── templates/
│   └── index.html              # 纯 HTML/CSS/JS 静态画廊模板
└── tests/
    └── test_pixiv_daily.py     # 单元测试
```

---

## 1. 本地安全获取 `PIXIV_REFRESH_TOKEN`

本项目使用 [`gppt`](https://github.com/eggplants/get-pixivpy-token) 走 Pixiv 官方 **OAuth2 PKCE** 登录流程获取 `REFRESH_TOKEN`，**全程不经过任何第三方网站**。

### 第一步：安装 `gppt`

建议在本地 Python 虚拟环境中安装：

```bash
pip install gppt
```

### 第二步：配置网络代理（如本地无法直连 Pixiv）

如果当前终端网络访问 Pixiv 受限，请先配置 `HTTPS_PROXY`（端口请替换为你的本地代理端口）：

- **macOS / Linux (`zsh` / `bash`)**：
  ```bash
  export HTTPS_PROXY=http://127.0.0.1:7890
  ```
- **Windows (PowerShell)**：
  ```powershell
  $env:HTTPS_PROXY="http://127.0.0.1:7890"
  ```

### 第三步：启动 OAuth2 PKCE 登录

在终端运行以下命令：

```bash
python -c "import gppt; t = gppt.oauth_login(); print('\nREFRESH_TOKEN:', t.refresh_token)"
```

终端会打开浏览器（或输出一个 Pixiv 登录链接，请手动复制到浏览器打开）。

### 第四步：浏览器抓包提取 `code`

由于 Pixiv 登录成功后的回调 URL 会触发浏览器跳转至自定义协议，你需要通过开发者工具捕获其中的 `code` 参数：

1. 在打开登录页面、**点击登录之前**，按 **`F12`**（macOS 可按 `Cmd + Option + I`）打开浏览器开发者工具，切换到 **`Network`**（网络）面板。
2. 勾选 **`Preserve log`**（保留日志）。
3. 在 Network 面板的 **`Filter`**（筛选框）中输入 `callback?`。
4. 在网页中完成 Pixiv 账号登录。
5. 登录成功后，在 Network 列表中找到匹配 `callback?` 的请求，复制其完整请求 URL 中 **`&code=...`** 对应的参数值（只复制 `code=` 后面的字符串，直到下一个 `&` 之前）。
6. **立刻**回到终端粘贴该 `code` 值并按回车（`code` 有效期极短，需尽快粘贴），终端随即会换取并打印出你的 `REFRESH_TOKEN`。

### 第五步：安全提醒

- **切勿**将 Pixiv 账号密码、Cookie 或 Token 输入任何在线第三方提取网站。
- 将 `REFRESH_TOKEN` 填入 GitHub Secrets 后，建议清理本地终端历史与剪贴板：
  - macOS / Linux 可在命令前加空格（若开启 `HISTCONTROL=ignorespace`）或运行 `history -c` / 删除 `~/.zsh_history` 中相关记录，并清空剪贴板（macOS 可运行 `pbcopy < /dev/null`）。
- **严禁**把 Token 硬编码进任何代码文件，或打印到任何公开日志、Issue、PR 中。

---

## 2. GitHub 仓库配置与 Pages 部署（`JurFal.github.io/dailypixiv`）

### 第一步：推送项目到 `JurFal/dailypixiv`

```bash
git init -b main
git add .
git commit -m "Initial Daily Pixiv setup"
git remote add origin https://github.com/JurFal/dailypixiv.git
git push -u origin main
```

### 第二步：添加 `PIXIV_REFRESH_TOKEN` Secret

1. 打开 GitHub 仓库 `https://github.com/JurFal/dailypixiv`。
2. 进入 **`Settings`** -> **`Secrets and variables`** -> **`Actions`**。
3. 点击右上角 **`New repository secret`**：
   - **Name**：`PIXIV_REFRESH_TOKEN`
   - **Secret**：粘贴上一步获取到的 `REFRESH_TOKEN`
4. 点击 **`Add secret`** 保存。

### 第三步：开启 GitHub Pages（GitHub Actions 模式）

1. 在仓库页面进入 **`Settings`** -> **`Pages`**。
2. 在 **`Build and deployment`** -> **`Source`** 下拉菜单中，选择 **`GitHub Actions`**。
3. 保存后，部署成功即可通过以下地址访问：
   **`https://JurFal.github.io/dailypixiv/`**

### 第四步：手动触发测试

1. 进入仓库 **`Actions`** 标签页，在左侧选择 **`Daily Pixiv Fetch & Deploy`**。
2. 点击右侧 **`Run workflow`**：
   - 若尚未配置 `PIXIV_REFRESH_TOKEN`，可以先勾选 **`Run in mock mode without PIXIV_REFRESH_TOKEN to test Pages deployment`**（`mock_mode: true`），测试 GitHub Pages 构建和发布流程是否畅通。
   - 配置好 Secret 后，保持 `mock_mode: false` 运行一次，即可抓取你当前关注画师过去 24 小时的全年龄新作。
3. 之后工作流会在每天 **`00:00 UTC`（北京时间每天早上 `08:00`）** 自动执行。

---

## 3. 本地 `--mock` 测试模式与开发预览

无需配置任何 Token 或联网，即可在本地生成 15 条模拟全年龄作品（含单图/多图、横竖构图、近 7 日分布及占位 WebP 图片）并预览静态页面：

```bash
# 1. 创建虚拟环境并安装依赖（推荐使用 Python 3.12）
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. 运行单元测试
python -m unittest discover -s tests -v

# 3. 运行 --mock 模式生成模拟数据与静态网页
python scripts/fetch_pixiv.py --mock

# 4. 启动本地静态服务器预览
python -m http.server -d dist 8000
```

随后在浏览器访问 `http://localhost:8000` 即可预览网页效果（也可直接双击打开 `dist/index.html`）。

如需本地验证真实抓取流程，可通过环境变量临时传入 Token（不要提交到仓库）：

```bash
PIXIV_REFRESH_TOKEN="你的_refresh_token" python scripts/fetch_pixiv.py
```

常用 CLI 参数（`fetch_pixiv.py`）：

- `--mock`：启用本地模拟数据模式（不联网、不校验 Token）。
- `--output-dir dist`：指定输出目录（默认为 `dist`）。
- `--hours 28`：指定回溯时间窗口小时数（默认为 `28`，覆盖 24 小时 + 2 小时沉淀延迟 + 2 小时重叠缓冲）。
- `--min-age-hours 2.0`：跳过发布不足 N 小时的新作，等待 Pixiv 完成 `sanity_level` 审核定级（默认为 `2.0`）。
- `--no-detail-check`：跳过下载前逐条调用 `illust_detail` 复核实时元数据的步骤。
- `--restrict all|public|private`：指定拉取公开关注、悄悄关注或全部（默认为 `all`）。
- `--skip-build`：仅抓取并更新 JSON 与图片，不重新生成 `index.html`。
- `--exclude-config <path>`：指定排除账号 JSON 配置文件（默认 `config/excluded_users.json`）。
- `--exclude-user-id <id>` / `--exclude-user-name <name>` / `--exclude-user-account <account>`：追加需要剔除的画师 ID、昵称或账号名（支持重复传参或英文逗号分隔）。

---

## 4. 剔除指定账户配置（默认剔除 `pixiv事務局`）

本项目默认在 [config/excluded_users.json](config/excluded_users.json) 中剔除 Pixiv 官方账号 **pixiv事務局**（“pixiv事务局”，用户 ID `11`），避免官方公告/活动图占用每日画廊。被剔除账号的作品在抓取阶段会直接跳过（不占用 `illust_detail` 请求额度），且在 `audit_sanity.py` 与 `fetch_pixiv.py` 运行时会自动清理此前已缓存的历史图片与记录。

可通过以下任意一种方式追加需要屏蔽的画师：

1. **修改仓库配置文件 [config/excluded_users.json](config/excluded_users.json)**（推荐）：
   ```json
   {
     "excluded_user_ids": [11],
     "excluded_user_names": ["pixiv事務局", "pixiv事务局"],
     "excluded_user_accounts": []
   }
   ```
2. **GitHub Actions Variables**：在仓库 `Settings -> Secrets and variables -> Actions -> Variables` 中按需添加以英文逗号分隔的变量 `PIXIV_EXCLUDED_USER_IDS`、`PIXIV_EXCLUDED_USER_NAMES`、`PIXIV_EXCLUDED_USER_ACCOUNTS`（会与配置文件合并生效）。
3. **命令行参数**：在本地运行 `fetch_pixiv.py` 或 `audit_sanity.py` 时传入 `--exclude-user-id 123456` / `--exclude-user-name 某画师`。

---

## 5. `sanity_level` (SL) 延迟更新监测与清洗机制

Pixiv 新作品刚发布时，其 `sanity_level` 往往暂时显示为 `2`，过一段时间后才会被系统或审核调整为 `4`、`6` 或被画师补加 `R-18` 标签。本项目通过三层防护应对该问题：

1. **沉淀窗口 + 回溯缓冲**：`fetch_pixiv.py` 默认跳过发布不足 `2.0` 小时（`--min-age-hours`）的极新作品，并将默认回溯窗口设为 `28` 小时（`--hours 28`），保证延后处理的作品会在下一次运行时无遗漏地被重新评估。
2. **下载前 `illust_detail` 实时复核**：绕过关注流缓存，在下载每幅新作品前调用 `api.illust_detail(illust_id)` 获取最新 `sanity_level`、`x_restrict` 与 `tags`，同时对已缓存的较旧作品进行复核并记录 `sl_checked_at`。
3. **每日前置清洗 + 每 8 小时巡检（`scripts/audit_sanity.py`）**：
   - `daily.yml` 每日在拉取新作前先运行 `python scripts/audit_sanity.py --skip-build`，保证最近 7 天内已上传的全部作品均已根据最新 SL 完成清洗。
   - `audit-sanity.yml` 每天 `08:00 UTC`（北京时间 `16:00`）与 `16:00 UTC`（北京时间 `00:00`）定时巡检已发布的近 7 天缓存；若发现任意作品 `sanity_level > 2`、`x_restrict != 0`、新增 `R-18` 标签或已删除/设私，立即删除对应 `.webp` 图片、更新 `dist/data/artworks.json` 并触发 GitHub Pages 重新部署（无变化时跳过部署）。

本地手动运行巡检脚本示例：

```bash
# 仅检查并输出报告，不删除文件（dry-run）
PIXIV_REFRESH_TOKEN="你的_refresh_token" python scripts/audit_sanity.py --dry-run

# 执行清洗并重建静态页面
PIXIV_REFRESH_TOKEN="你的_refresh_token" python scripts/audit_sanity.py

# 基于 --mock 生成的数据离线演练 SL 变更清洗流程
python scripts/fetch_pixiv.py --mock
python scripts/audit_sanity.py --mock
```

---

## 6. 仓库体积防膨胀与 7 天滚动清理说明

如果直接把每天抓取的二进制图片按普通 commit 持续提交到 `main` 分支，即使本地删除了旧图片，Git 历史对象库仍会永久保留所有历史图片，导致仓库体积无限增长。

本项目的 `.github/workflows/daily.yml` 采用 **单提交孤儿分支（`pages-data`）** 策略解决该问题：

1. `main` 分支在 `.gitignore` 中忽略 `dist/`，始终保持纯源码、轻量干净。
2. 每次工作流启动时，先从 `origin/pages-data` 恢复最近 7 天的 `data/artworks.json` 与 `images/` 快照到 `dist/`。
3. `scripts/fetch_pixiv.py` 合并当日新增作品并执行 `prune_expired_data()`，彻底清除超过 7 天的日期目录、孤立图片文件及 JSON 记录。
4. 工作流在一个临时目录中创建全新的孤儿分支 `pages-data`（仅包含当前最近 7 天快照的单个 commit），并通过 `git push --force` 覆盖远程 `pages-data` 分支，最后使用官方 `actions/upload-pages-artifact` + `actions/deploy-pages` 发布站点。

这样既能完整保留近 7 天的历史展品与图片，又能让远程仓库的 Git 历史体积始终维持在最近 7 天窗口的常量水平。
