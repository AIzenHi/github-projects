# GitHub 项目看板（github-projects）

只读扫描本机装的开源项目与自有工程，自动提取上游 `owner/repo`，生成一个本地单页看板（http://127.0.0.1:8801）。

- 地址：http://127.0.0.1:8801
- 依赖：只用 Python 标准库（3.9+），不联网、不装包、不引 CDN、不引框架
- 性质：**只读**扫描；除本目录 `.cache.json` 外不改任何文件，也不执行被扫目录里的脚本
- 扫描根全部可配：`--roots` 参数、`--config` 文件或同目录 `roots.json`，代码里没有任何写死的路径

## 快速开始

```bash
# 1. 最简：指定一个（或多个）扫描根
python server.py --roots "~/repos:2:oss,~/myprojects:2:own"

# 2. 或者把 roots.json.example 复制成 roots.json 再改路径（之后直接 python server.py）
#    Windows 下复制：copy roots.json.example roots.json
cp roots.json.example roots.json

# 3. 只启动服务，不开浏览器；换端口
python server.py --no-open --port 8801
```

启动后打开 http://127.0.0.1:8801 （不加 `--no-open` 时会自动打开浏览器）。Windows 也可以双击 `start.bat`（内部执行 `py -3 server.py`，失败回退 `python server.py`）。

**没有配置扫描根时**：程序会打印提示并**扫描当前目录**（当前目录下含 `.git`、README 或包清单的子目录算项目）。所以 `python server.py` 在最开始找不到 `roots.json` 时也不会报错。

### `--roots` 语法

逗号分隔多条，每条是 `路径[:深度[:类型[:名称]]]`：

| 字段 | 含义 | 默认 |
|---|---|---|
| 路径 | 扫描根目录；支持 `~` 与环境变量，相对路径按启动时工作目录解析 | 必填 |
| 深度 | 递归下钻层数，`1` 只看直接子目录 | `2` |
| 类型 | `oss`（开源/第三方）或 `own`（自有工程） | `oss` |
| 名称 | 界面左下角与详情里显示的分区名 | `开源项目` / `自有工程` |

例：`--roots "~/repos:2:oss,~/myprojects:2:own:我的工程"`（Windows 下也可写带盘符的绝对路径，如 `X:/repos:2:oss`）。只扫一个目录也可以用 `--root <目录>`（可重复）。

### `roots.json` 配置（推荐的长期用法）

```json
{
  "roots": [
    {"path": "~/repos", "depth": 2, "kind": "oss", "label": "repos"},
    {"path": "~/myprojects", "depth": 2, "kind": "own", "label": "我的工程",
     "containers": ["projects", "experiments"], "strict": true, "exclude": ["archive", "old"]}
  ],
  "ledgers": {
    "oss": "~/repos/_index.md",
    "own": "~/myprojects/_index.md"
  }
}
```

- `kind`：`oss` 或 `own`。`own` 根可以用 `containers` 指定「分类容器」目录名——容器自身不算项目、其直接子目录才算项目；`strict: true` 时容器内的子目录必须带项目特征（`.git` / README / 包清单）才算。
- `exclude`：目录名命中即跳过（不进看板也不下钻）。
- `ledgers`（可选）：两本可选的 markdown 台账路径；不配或文件不存在就当成没有台账，不报错。列格式见下文「四层数据来源」。
- 完整样例见本目录 `roots.json.example`。

## 界面怎么读

页面分两栏：左边是范围和分类导航，右边是按分类排开的项目清单。

| 区域 | 说明 |
|---|---|
| 左上「开源项目 / 自有工程」 | 两组视图，对应 `oss` 根与 `own` 根。数量是实时扫描结果 |
| 左侧分类 | 开源项目按 `catalog.json` 的 `categories` 分（自带 5 个通用用途：内容生产、采集/发布与自动化、开发与 Agent、资料与学习、小工具与实验）；自有工程按 `ownCategories` 分（默认一个「自有工程」）。点分类只看该类，点「全部」回总览；0 项的分类不显示 |
| 右侧每一行 | 第一行：项目名 + 上游 `owner/repo` 链接。第二行：一句用途。第三行：相对扫描根的路径、体积，以及 `.git / .venv / node_modules / 说明待补` 小标记 |
| 点任意一行 | 右侧滑出详情：完整用途、台账原句、README 摘要、运行依赖、路径、上游来源、版本控制、体积、最后改动、台账登记、说明来源；底部可「打开目录 / 复制路径 / 打开上游」 |
| 搜索框 | 搜名称、用途、台账原句、上游、路径、依赖、分区名；命中的字会高亮。按 `/` 聚焦，`Esc` 清空 |
| 右上按钮 | 「重新扫描」强制重扫全部扫描根；「停止服务」结束后台 python 进程 |
| 深色模式 | 跟随系统 `prefers-color-scheme` |

## 四层数据来源（越靠上越优先）

| 层 | 来源 | 提供什么 |
|---|---|---|
| ① 人工目录（卡片首选） | 本目录 `catalog.json` | 每个项目**一句用途速览**、**用途分类**；可补齐上游 repo，或把放在自有根里的第三方仓改判为开源（`kind`） |
| ② 可选台账 | `roots.json` 的 `ledgers` 里配置的 markdown 表格 | 台账原句（详情里的「台账原句」）、上游 owner/repo、运行依赖 |
| ③ 自动发现 | 扫描根逐层下钻 | 把没写过台账的新项目也找出来；**不依赖 `.git`** |
| ④ 状态核对 | 每个项目目录实测 | 体积、最后改动、`.git` 与分支、`.venv` / `node_modules`、README、语言元数据文件 |

「用途」取值顺序：**`catalog.json` 的 `desc` → 台账「用途」列 → README 首个有效段落（跳过 badge / 图片 / 纯链接 / HTML / 导航条，截 220 字）→ 显示「说明待补」**。
`descSource` 字段记录来源（`速览` / `台账` / `README`），详情里的「说明来源」直接展示。

### `catalog.json` 怎么维护

改它不用动代码，保存后点页面右上「重新扫描」即可生效（20 秒内存缓存，强制刷新会重读文件）。

```json
{
  "categories": [
    {"key": "content", "name": "内容生产", "blurb": "把想法或文本变成视频、动画、配音、图片与 3D 模型"}
  ],
  "ownCategories": [
    {"key": "own-project", "name": "自有工程", "blurb": "自己写、自己维护的工程"}
  ],
  "items": {
    "your-repo": {"category": "dev", "desc": "一句话说明这个项目是干什么的"},
    "my-tool":   {"category": "misc", "desc": "小工具，catalog 写了 desc 就优先用它"},
    "my-project":{"kind": "own", "category": "own-project", "desc": "自有工程可只写 desc"}
  }
}
```

- `items` 的键是**项目目录名**（大小写不敏感匹配）。
- 每条可写：`desc`（卡片用途速览）、`category`（分类 key，必须在对应分类表里）、`repo`（补上游 `owner/repo`，只在本地提取都失败时兜底）、`kind`（`oss` / `own`，改判归属）。
- 仓库自带的 `catalog.json` 里 `items` 只有 3 条示例（`your-repo` / `my-tool` / `my-project`），请换成自己的项目名或删掉。
- `categories` 的数组顺序就是页面左侧和正文的分类顺序。

可选台账的列格式（只认 markdown 表格，代码块/正文里的表格不读）：

- `oss` 台账：`目录 | 上游 | 用途 | 运行时依赖`
- `own` 台账：`项目 | 一句话 | 入口 | 文件/体积`

## 自动发现的判定规则

### `oss` 根（开源 / 第三方）

任一命中即算项目：`.git/config` 里能取到 origin；有 `README*`；有 `package.json` / `pyproject.toml` / `Cargo.toml` / `go.mod` / `setup.py` / `requirements.txt`；有 `.github/workflows`；目录名以 `-main` / `-master` 结尾。命中即停，不再下钻它的子目录（避免把 monorepo 的子目录全列出来）。

排除：`.` 或 `_` 开头的目录、`node_modules`、`venv`、`.venv`、`env`、`site-packages`、`__pycache__`、`*.git` 裸库、带 `pyvenv.cfg` 的解释器环境，以及 `roots.json` 里 `exclude` 的目录。`realpath` 去重，指向同一处的符号链接 / junction 不会重复计数。深度 ≥3 的子目录只认强特征（`.git` / 代码清单 / workflows），免得把只有 README 的子文件夹当项目。

### `own` 根（自有工程）

- 顶层目录默认本身就是项目，命中即止。
- 如果配置了 `containers`：容器目录自身不算项目，它的直接子目录才算；`strict: true` 时容器下的子目录必须带项目特征。
- 需要排除的归档、草稿目录写进 `exclude`。

## 上游（这是哪个 GitHub 仓库）

命中即停，依次是：`.git/config` 的 `url =` → 台账「上游」列 → `catalog.json` 的 `repo` → `package.json` / `pyproject.toml` / `Cargo.toml` / `setup.py` 的仓库字段 → README 首屏第一个仓库链接（前 40 个非空行，跳过表格行；最多看 4 个 README 同族文件）。都没有就显示「上游未记录」，不猜、不联网。

`git+https://`、`git@github.com:`、`ssh://git@github.com/`、`.git` 后缀、`#readme` 归一化成 `https://github.com/owner/repo`；`github.com/features`、`/sponsors`、`/marketplace`、`/topics` 这类非仓库路径丢弃。

## 体积怎么算

- 手写 `scandir` 递归，**不进入** `node_modules`、`.git`、`.venv`、`venv`、`env`、`site-packages`、`__pycache__`，只算项目源码本身。
- 单项目上限 3 秒、全部上限 25 秒、单项目超过 5 万文件即停；超限显示「未统计」而不是卡死。
- 体积异步补：首屏先出骨架，前端每 0.8 秒取 `/api/sizes` 增量刷新；`.cache.json` 缓存结果，下次启动复用。扫描根配置变了旧缓存自动作废。

## 限制 / 已知取舍

- **`.cache.json` 是派生缓存**：删掉只是下次冷启动慢一点；已 gitignore。
- **`.git` 只读 origin 与分支**，不跑 `git fetch`，所以不判断有没有新提交。
- **说明优先级带来的偏差**：`catalog.json` 写了就优先显示它，写错要改那份文件；台账写错同理。
- **超过 200KB 的 README 直接跳过**；上游提取只读 README 前 8KB。
- **「上游未记录」不联网、不猜**。
- **「打开目录」只在服务端本机可用**：`/api/open` 只允许扫描根内的路径（防误开任意路径），在别的机器上访问页面时打不开本地目录属正常。
- **元数据可能指向上游的祖先项目**（fork 来源等），工具照抄并在详情里标明「上游来源」。
- 端口默认 8801；被占用时 `server.py` 只打开已有页面，不抢占端口。
- 只支持 Windows / macOS / Linux 的本机 `127.0.0.1` 监听，不提供鉴权，不要暴露到公网。

## 如何自测

```bash
# 起服务（用一个空目录或临时目录当扫描根，避免扫到别的东西）
mkdir -p ./_demo_root
python server.py --no-open --port 8899 --root ./_demo_root

# 另开一个终端
curl -s http://127.0.0.1:8899/api/scan | python -m json.tool | head -30

# /api/open 只允许扫描根内的路径，根外必须返回 ok:false
curl -s -X POST http://127.0.0.1:8899/api/open --data-raw '{"path":"/etc"}'

# 用完停掉
curl -s -X POST http://127.0.0.1:8899/api/shutdown
```

页面还支持几个排查用查询参数：`?kind=own` 落在自有工程、`?cat=dev` 只看某分类、`?open=项目名` 直接展开某张卡片、`?scroll=bottom` 滚到底。

## 文件

| 文件 | 作用 |
|---|---|
| `server.py` | 扫描 + HTTP 服务（`/api/scan`、`/api/sizes`、`/api/open`、`/api/shutdown`） |
| `catalog.json` | **人工整理层**：分类定义 + 项目用途速览 / 分类 / 可选上游 / 归属改判（自带示例条目） |
| `index.html` | 单页界面（无外部依赖、无 CDN、无框架） |
| `roots.json.example` | 扫描根配置样例，复制为 `roots.json` 后修改 |
| `start.bat` | Windows 启动入口（`%~dp0` 相对路径） |
| `.cache.json` | 派生缓存（自动生成，可删，已 gitignore） |
| `LICENSE` | MIT |

## 接口

| 路径 | 说明 |
|---|---|
| `GET /api/scan` | 扫描结果 JSON（`?force=1` 强制重扫）。含 `items`、`stats`、`categories`、`roots`、`ledgers`、`errors` |
| `GET /api/sizes` | 后台体积统计进度与结果 |
| `POST /api/open` | 用系统文件管理器打开扫描根内的目录（只允许扫描根内） |
| `GET /api/ping` | 存活探测 |
| `POST /api/shutdown` | 退出服务 |
