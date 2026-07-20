"""
小红书数据分析 - 分析爬取到本地的文件

"""

import os
import re
import json
import glob
import time
import random
from datetime import datetime

import matplotlib
matplotlib.use("Agg")          # 纯保存文件不弹窗，避免和wxPython等GUI冲突
import matplotlib.pyplot as plt

# 复用你写好的大模型调用函数（在别的文件就改模块名）
# search.py 有 if __name__ == "__main__" 保护，import 不会触发爬虫
from search import call_deepseek

# ============ 配置区域 ============
DATA_DIR = "xhs_data"                    # 爬虫数据目录
KEY_SENTENCE = "马尔代夫值得去吗？"        # 最初的问句
DEEPSEEK_API_KEY =            # 换成真实Key
REPORT_DIR = "xhs_analysis"              # 分析报告输出目录

MAX_CONTENT_LEN = 500        # 单帖正文送入大模型的最大长度（截断防爆token）
MAX_COMMENTS_PER_POST = 30   # 单帖最多送入的评论条数
MAX_COMMENT_LEN = 120        # 单条评论最大长度
LLM_RETRY = 2                # 单次大模型调用重试次数
LLM_GAP_MIN = 1
# 调用间隔（秒），避免限流
LLM_GAP_MAX = 3
# ==================================


def _extract_json_block(text: str):
    """
    从大模型返回文本中提取第一个 {...} 或 [...] JSON块并解析
    兼容markdown代码块、前后带解释文字等情况，解析失败返回None
    """
    if not text:
        return None
    text = text if isinstance(text, str) else str(text)
    text = re.sub(r'```(?:json)?', '', text).strip()   # 去掉markdown代码块标记
    for pattern in (r'\{.*\}', r'\[.*\]'):             # 优先找对象，再找数组
        m = re.search(pattern, text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                continue
    try:
        return json.loads(text)
    except Exception:
        return None


def _call_llm(prompt: str, api_key: str, retries: int = LLM_RETRY):
    """带重试的大模型调用，返回解析后的JSON对象（全部失败返回None）"""
    for attempt in range(1, retries + 1):
        try:
            resp = call_deepseek(prompt, api_key)
            data = _extract_json_block(resp)
            if data is not None:
                return data
            print(f"[WARN] 大模型返回无法解析为JSON (第{attempt}次)")
        except Exception as e:
            print(f"[WARN] 大模型调用失败: {str(e)[:80]} (第{attempt}次)")
        time.sleep(random.uniform(1, 2))
    return None


def load_all_posts(data_dir: str = DATA_DIR) -> list:
    """读取数据目录下所有JSON文件，合并帖子并按URL去重"""
    json_files = glob.glob(os.path.join(data_dir, "*.json"))
    if not json_files:
        print(f"[ERROR] {data_dir} 下没有找到JSON数据文件")
        return []
    print(f"[INFO] 找到 {len(json_files)} 个数据文件")

    posts, seen = [], set()
    for fp in json_files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                continue
            for p in data:
                # 多个搜索词可能爬到同一个帖子，按URL去重（没URL就用标题+作者）
                key = p.get("url") or (p.get("title", "") + p.get("author", ""))
                if key in seen:
                    continue
                seen.add(key)
                p["_source_file"] = os.path.basename(fp)
                posts.append(p)
        except Exception as e:
            print(f"[WARN] 读取 {fp} 失败，跳过: {e}")
    print(f"[INFO] 共加载 {len(posts)} 个去重后的帖子")
    return posts


def build_post_text(post: dict, max_comments: int = MAX_COMMENTS_PER_POST) -> str:
    """把单个帖子（含评论树）压缩成喂给大模型的紧凑文本"""
    lines = [
        f"【标题】{post.get('title', '')}",
        f"【正文】{(post.get('content', '') or '')[:MAX_CONTENT_LEN]}",
        f"【互动】点赞{post.get('like_count', '')} "
        f"收藏{post.get('collect_count', '')} 评论{post.get('comment_count', '')}",
    ]
    comments = post.get("comments", [])[:max_comments]
    if comments:
        lines.append("【评论】")
        for c in comments:
            content = (c.get("content", "") or "")[:MAX_COMMENT_LEN]
            if content:
                lines.append(f"- {content} (赞{c.get('like_count', '0')})")
            for r in c.get("replies", []):
                rcontent = (r.get("content", "") or "")[:MAX_COMMENT_LEN]
                if rcontent:
                    lines.append(f"  └ 回复@{r.get('reply_to', '')}: {rcontent}")
    return "\n".join(lines)


def extract_answer_options(key_sentence: str, api_key: str) -> list:
    """第1步：让大模型为问句生成候选答案选项（2-4个，互斥且穷尽）"""
    prompt = (
        f'有一个问句："{key_sentence}"\n'
        f'请给出这个问题的所有主要答案选项（2-4个，互斥且穷尽）。\n'
        f'要求：\n'
        f'1. 只输出JSON数组，例如 ["值得去", "不值得去", "看情况/因人而异"]\n'
        f'2. 选项要简短（10字以内）'
    )
    print(f"[LLM] 正在为问句生成答案选项: {key_sentence}")
    data = _call_llm(prompt, api_key)
    if isinstance(data, list) and data:
        options = [str(o).strip() for o in data if str(o).strip()][:4]
        print(f"[LLM] 答案选项: {options}")
        return options
    # 兜底：是非问句默认两个选项
    print("[WARN] 选项生成失败，使用兜底选项")
    return ["值得/肯定", "不值得/否定"]


def analyze_post(post: dict, key_sentence: str, options: list, api_key: str) -> dict:
    """第2步：分析单个帖子的立场归属 + 抽取支撑原文，失败返回None"""
    options_str = "、".join(options)
    prompt = f"""用户在讨论一个问题："{key_sentence}"
候选答案选项：{options_str}

下面是一篇小红书帖子及其评论：
{build_post_text(post)}

请分析这篇帖子（含评论）对上述问题的立场，只输出JSON对象：
{{
  "option": "立场最接近的选项（必须从候选选项中选一个；完全无关或纯中立无法判断则填 \\"无法判断\\"）",
  "confidence": "高/中/低",
  "evidence": ["支撑该立场的原文摘录1", "原文摘录2"],
  "reason": "一句话说明判断理由"
}}
注意：evidence里的内容必须是帖子或评论中的原文，不要自己编。"""

    data = _call_llm(prompt, api_key)
    if not isinstance(data, dict):
        return None
    return {
        "option": str(data.get("option", "无法判断")).strip(),
        "confidence": str(data.get("confidence", "")).strip(),
        "evidence": [str(e).strip() for e in data.get("evidence", [])
                     if str(e).strip()][:5],
        "reason": str(data.get("reason", "")).strip(),
        "post_title": post.get("title", ""),
        "post_url": post.get("url", ""),
        "post_author": post.get("author", ""),
        "like_count": post.get("like_count", ""),
    }


def aggregate_results(analyses: list, options: list) -> dict:
    """第3步：按选项聚合所有帖子的分析结果"""
    report = {opt: {"count": 0, "evidences": [], "confidences": []} for opt in options}
    report["无法判断"] = {"count": 0, "evidences": [], "confidences": []}
    for a in analyses:
        opt = a["option"]
        # 大模型可能返回带细微差异的选项文本，做包含式模糊归并
        matched = next((o for o in report if o in opt or opt in o), None)
        if matched is None:
            report[opt] = {"count": 0, "evidences": [], "confidences": []}
            matched = opt
        report[matched]["count"] += 1
        report[matched]["confidences"].append(a["confidence"])
        for ev in a["evidence"]:
            report[matched]["evidences"].append({
                "quote": ev,
                "post_title": a["post_title"],
                "post_url": a["post_url"],
                "post_author": a["post_author"],
                "reason": a["reason"],
            })
    return report


def summarize_option(key_sentence: str, option: str, evidences: list,
                     api_key: str, max_evid: int = 15) -> str:
    """第4步：对某选项下的所有证据生成一段话总结（失败返回空串，不影响主流程）"""
    ev_text = "\n".join(
        f"- {e['quote']}（来自帖子《{e['post_title']}》）"
        for e in evidences[:max_evid]
    )
    prompt = f"""问题是："{key_sentence}"
以下是小红书帖子/评论中支持"{option}"这一观点的原文摘录：
{ev_text}

请总结这些用户支持"{option}"的核心论据（150字以内，用①②③分点）。
直接输出总结文字，不要JSON。"""
    try:
        resp = call_deepseek(prompt, api_key)
        return (resp if isinstance(resp, str) else str(resp)).strip()
    except Exception as e:
        print(f"[WARN] 总结选项[{option}]失败: {e}")
        return ""


def save_report(question: str, options: list, aggregated: dict,
                summaries: dict, analyses: list):
    """保存报告：JSON完整版 + Markdown可读版"""
    os.makedirs(REPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_q = re.sub(r'[\\/:*?"<>|]', "_", question)

    # JSON完整版（含逐帖分析明细，方便程序二次处理）
    full = {
        "question": question,
        "options": options,
        "generated_at": ts,
        "total_posts_analyzed": len(analyses),
        "options_report": {
            opt: {"count": v["count"],
                  "summary": summaries.get(opt, ""),
                  "evidences": v["evidences"]}
            for opt, v in aggregated.items()
        },
        "per_post_analysis": analyses,
    }
    json_path = os.path.join(REPORT_DIR, f"{safe_q}_{ts}_analysis.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(full, f, ensure_ascii=False, indent=2)

    # Markdown可读版
    md_path = os.path.join(REPORT_DIR, f"{safe_q}_{ts}_report.md")
    lines = [f"# {question}", "",
             f"> 共分析 {len(analyses)} 篇小红书帖子（含评论），生成时间 {ts}", ""]
    for opt, v in aggregated.items():
        lines.append(f"## {opt}（{v['count']} 篇支持）")
        if summaries.get(opt):
            lines += ["", summaries[opt], ""]
        if v["evidences"]:
            lines.append("**支撑原文：**")
            for e in v["evidences"]:
                lines.append(
                    f"- {e['quote']} ——《{e['post_title']}》"
                    f"@{e['post_author']} ([链接]({e['post_url']}))"
                )
            lines.append("")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"[SAVE] 分析报告已保存:")
    print(f"  - {json_path}")
    print(f"  - {md_path}")


def plot_report(question: str, aggregated: dict,
                save_dir: str = REPORT_DIR) -> str:
    """
    【新增】把分析结果画成一张三联统计图，保存PNG到本地
      左：各选项支持帖子数（柱状图）
      中：立场占比（饼图）
      右：各选项置信度分布（堆叠柱状图）
    """
    # 中文字体（Windows自带微软雅黑/黑体），防止图表中文变方块
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
    plt.rcParams["axes.unicode_minus"] = False

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_q = re.sub(r'[\\/:*?"<>|]', "_", question)

    opts = list(aggregated.keys())
    counts = [aggregated[o]["count"] for o in opts]
    COLOR_POOL = ["#4CAF50", "#F44336", "#FF9800", "#2196F3", "#9C27B0", "#795548"]
    colors = [COLOR_POOL[i % len(COLOR_POOL)] for i in range(len(opts))]
    for i, o in enumerate(opts):
        if "无法判断" in o:
            colors[i] = "#BDBDBD"      # “无法判断”固定灰色

    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(18, 6))
    fig.suptitle(f"{question} —— 小红书舆情统计", fontsize=16, fontweight="bold")

    # ---- 左：各选项支持帖子数（柱状图 + 数值标注）----
    bars = ax1.bar(opts, counts, color=colors)
    ax1.set_title("各选项支持帖子数")
    ax1.set_ylabel("帖子数")
    for bar, c in zip(bars, counts):
        ax1.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.05,
                 str(c), ha="center", va="bottom", fontsize=12, fontweight="bold")
    ax1.set_ylim(0, max(counts + [1]) * 1.2)
    ax1.tick_params(axis="x", rotation=15)

    # ---- 中：立场占比（饼图）----
    nonzero = [(o, c, color) for o, c, color in zip(opts, counts, colors) if c > 0]
    if nonzero:
        total = sum(counts)
        ax2.pie([c for _, c, _ in nonzero],
                labels=[f"{o}\n{c}篇({c / total * 100:.0f}%)" for o, c, _ in nonzero],
                colors=[color for _, _, color in nonzero],
                startangle=90, counterclock=False,
                wedgeprops={"edgecolor": "white", "linewidth": 1.5})
    else:
        ax2.text(0.5, 0.5, "无数据", ha="center", va="center", fontsize=14)
    ax2.set_title("立场占比")

    # ---- 右：各选项置信度分布（堆叠柱状图）----
    conf_colors = {"高": "#2E7D32", "中": "#F9A825", "低": "#C62828"}
    bottom = [0] * len(opts)
    for lv in ["高", "中", "低"]:
        lv_counts = [aggregated[o]["confidences"].count(lv) for o in opts]
        ax3.bar(opts, lv_counts, bottom=bottom,
                color=conf_colors[lv], label=f"置信度-{lv}")
        for i, (b, v) in enumerate(zip(bottom, lv_counts)):
            if v > 0:
                ax3.text(i, b + v / 2, str(v), ha="center", va="center",
                         color="white", fontsize=11, fontweight="bold")
        bottom = [b + v for b, v in zip(bottom, lv_counts)]
    ax3.set_title("各选项置信度分布")
    ax3.set_ylabel("帖子数")
    ax3.legend()
    ax3.tick_params(axis="x", rotation=15)

    plt.tight_layout(rect=[0, 0, 1, 0.93])
    os.makedirs(save_dir, exist_ok=True)
    chart_path = os.path.join(save_dir, f"{safe_q}_{ts}_chart.png")
    plt.savefig(chart_path, dpi=150, bbox_inches="tight")
    plt.close(fig)              # 释放内存，防止批量跑时越攒越多
    print(f"[SAVE] 统计图表已保存: {chart_path}")
    return chart_path


def analyze_key_sentence(key_sentence: str = KEY_SENTENCE,
                         api_key: str = None, data_dir: str = DATA_DIR):
    """主入口"""
    api_key = api_key or DEEPSEEK_API_KEY
    if not api_key or not api_key.isascii() or not api_key.startswith("sk-"):
        raise ValueError(
            f"DeepSeek API Key 未正确配置: {api_key!r}\n"
            f"请填入真实Key（sk-开头的纯英文串）"
        )

    # 1. 读取全部爬取数据
    posts = load_all_posts(data_dir)
    if not posts:
        return

    # 2. 生成答案选项
    options = extract_answer_options(key_sentence, api_key)

    # 3. 逐帖分析（失败的帖子跳过，不中断）
    analyses = []
    for i, post in enumerate(posts, 1):
        print(f"\n[{i}/{len(posts)}] 分析帖子: {post.get('title', '')[:30]}...")
        result = analyze_post(post, key_sentence, options, api_key)
        if result:
            analyses.append(result)
            print(f"  → 立场: {result['option']} | 置信度: {result['confidence']}"
                  f" | 理由: {result['reason'][:50]}")
        else:
            print(f"  → 分析失败，跳过该帖")
        time.sleep(random.uniform(LLM_GAP_MIN, LLM_GAP_MAX))

    if not analyses:
        print("[ERROR] 没有成功的分析结果")
        return

    # 4. 按选项聚合并逐选项生成总结
    aggregated = aggregate_results(analyses, options)
    summaries = {}
    for opt, v in aggregated.items():
        if opt == "无法判断" or not v["evidences"]:
            continue
        print(f"[LLM] 正在总结选项: {opt} ...")
        summaries[opt] = summarize_option(key_sentence, opt, v["evidences"], api_key)
        time.sleep(random.uniform(LLM_GAP_MIN, LLM_GAP_MAX))

    # 5. 控制台概览 + 保存报告
    print("\n" + "=" * 60)
    print(f"[RESULT] 问句: {key_sentence}")
    for opt, v in aggregated.items():
        print(f"  {opt}: {v['count']} 篇支持")
    print("=" * 60)
    # save_report(key_sentence, options, aggregated, summaries, analyses)
    save_report(key_sentence, options, aggregated, summaries, analyses)

    # 6. 生成统计图表（失败不影响已保存的报告）
    try:
        plot_report(key_sentence, aggregated)
    except Exception as e:
        print(f"[WARN] 统计图表生成失败（报告已保存，不受影响）: {e}")


if __name__ == "__main__":
    analyze_key_sentence(KEY_SENTENCE)