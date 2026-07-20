# 小红书舆情分析系统

输入一个问句（如"马尔代夫值得去吗？"），自动完成：**大模型拆词 → 小红书多关键词搜索 → 拟人化爬取帖子+评论 → 大模型立场分析 → 输出报告和统计图表**。

## 功能一览

| 模块 | 文件 | 功能 |
|---|---|---|
| 爬虫 | `search.py` | 大模型拆分搜索词 → Playwright 拟人化爬取帖子正文+评论树 |
| 分析 | `analyze_xhs_data.py` | 读取爬取结果，逐帖判断立场、为每个答案选项聚合证据，输出报告+统计图 |

**爬虫特性**
- 大模型自动把问句拆成核心关键词，再生成最多 3 个相关搜索词，逐个搜索
- 拟人鼠标轨迹（贝塞尔曲线移动、过冲修正、变速点击），降低被风控概率
- 固定设备指纹 + Cookie 持久化，首次扫码登录后免登录
- 失败自动截图存证、多策略重试、单帖失败不中断

**分析特性**
- 大模型自动生成问句的答案选项（如：值得去 / 不值得去 / 看情况）
- 逐帖分析立场归属 + 置信度 + 原文证据摘录（证据必须来自原文，可回溯）
- 按选项聚合并生成①②③式论据总结
- 输出 JSON 结构化数据 + Markdown 可读报告 + 三联统计图（柱状/饼图/置信度堆叠）

## 环境依赖

```bash
pip install playwright matplotlib
playwright install chromium   # 首次运行需要
```

推荐使用系统 Chrome（代码会自动检测，没有则降级到 Chromium）。

## 配置

### 1. `search.py` 配置区

```python
KEY_SENTENCE = "马尔代夫值得去吗？"   # 要调研的问句
DEEPSEEK_API_KEY = "sk-xxxxxxxx"      # DeepSeek API Key（必须真实Key）
OPEN_POST_COUNT = 5                   # 每个搜索词打开的帖子数
MAX_COMMENT_COUNT = 30                # 每个帖子最多提取的评论数
HEADLESS = False                      # 建议 False，方便首次扫码登录
```

### 2. `analyze_xhs_data.py` 配置区

```python
KEY_SENTENCE = "马尔代夫值得去吗？"   # 与爬虫的问句保持一致
DEEPSEEK_API_KEY = "sk-xxxxxxxx"      # 同上
DATA_DIR = "xhs_data"                 # 爬虫数据目录（默认即可）
```

## 使用步骤

### 第一步：爬取数据

```bash
python search.py
```

- 首次运行会打开浏览器，**手动扫码登录小红书**，回车确认后自动继续
- Cookie 保存在 `xhs_cookies.json`，后续运行免登录
- 设备指纹保存在 `device_profile.json`，删除后视为"换了一台新设备"
- 结果输出到 `xhs_data/`：每个搜索词一套 JSON + 帖子CSV + 评论CSV

### 第二步：分析数据

```bash
python analyze_xhs_data.py
```

自动读取 `xhs_data/` 下所有 JSON（按 URL 去重），逐帖调用大模型分析，输出到 `xhs_analysis/`：

| 文件 | 内容 |
|---|---|
| `*_analysis.json` | 完整结构化结果：每个选项的支持数、总结、逐条证据及来源链接、逐帖明细 |
| `*_report.md` | 可读报告：每个选项的论据总结 + 用户原话引用 + 出处 |
| `*_chart.png` | 三联统计图：选项支持数 / 立场占比 / 置信度分布 |

## 目录结构

```
project/
├── search.py                # 爬虫主程序
├── analyze_xhs_data.py      # 分析主程序
├── xhs_cookies.json         # 登录Cookie（自动生成）
├── device_profile.json      # 固定设备指纹（自动生成）
├── failures/                # 失败现场截图+HTML（自动生成）
├── xhs_data/                # 爬取的原始数据
│   └── {搜索词}_{时间戳}.json / _posts.csv / _comments.csv
└── xhs_analysis/            # 分析报告
    └── {问句}_{时间戳}_analysis.json / _report.md / _chart.png
```

## 常见问题

**1. 报 `'ascii' codec can't encode characters`**
API Key 没换成真实的（比如还带着中文占位符"你的"）。请求头只允许 ASCII，换成 sk- 开头的真实 Key 即可。

**2. 登录检测反复失败**
先手动刷新浏览器页面确认已登录；不行就删掉 `xhs_cookies.json` 重新扫码。

**3. 图表中文显示为方块**
代码已设置微软雅黑/黑体。非 Windows 系统需自行安装中文字体并修改 `plot_report` 里的 `font.sans-serif`。

**4. 大模型返回格式异常**
内置了 JSON 提取容错（兼容 markdown 代码块、序号、多余解释文字），单帖解析失败会自动跳过，不中断整体流程。

**5. 爬取速度慢**
这是刻意的——拟人间隔、随机等待、10% 概率深度浏览都是为了降低封号风险。参数都在配置区，自行权衡调整。

## 注意事项

- 本项目仅供个人学习研究，请遵守小红书用户协议与相关法律法规，控制爬取频率，勿用于商业用途
- DeepSeek API 按 token 计费，分析阶段调用次数 ≈ 帖子数 + 选项数 + 1，量大时注意成本
