"""
小红书关键词搜索 + 自动打开N个帖子 - 高鲁棒性版

"""
import csv
import re
import os
import math
import json
import time
import random
import traceback
from datetime import datetime
from urllib.parse import quote
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
from playwright._impl._errors import TargetClosedError

from llm import call_deepseek

# ============ 配置区域 ============
COOKIE_FILE = "xhs_cookies.json"          # Cookie保存路径
KEY_SENTENCE = "马尔代夫值得去吗？"           # 搜索关键句
HEADLESS = False                           # False=显示浏览器窗口
MAX_RETRY = 2                              # 页面加载最大重试次数
GOTO_TIMEOUT = 60_000                      # 导航超时60秒（全新Chrome首次联网慢）
READY_TIMEOUT = 30_000                     # 页面元素就绪超时
FAILURE_DIR = "failures"                   # 失败截图保存目录

# 【新增】评论与保存配置
MAX_COMMENT_COUNT = 30                     # 每个帖子最多提取的评论数
MAX_COMMENT_SCROLL = 5                     # 评论区最大滚动次数（滚到底提前停）
DATA_DIR = "xhs_data"                      # 数据保存目录

# 【新增】帖子打开配置
OPEN_POST_COUNT = 5                        # 自动打开的帖子数量
POST_INTERVAL_MIN = 5                      # 帖子间最小间隔（秒）
POST_INTERVAL_MAX = 15                      # 帖子间最大间隔（秒）

# 【新增】爬取完成后关闭配置
CLOSE_DELAY_MIN = 3                        # 爬取完成后最小延迟关闭（秒）
CLOSE_DELAY_MAX = 8                        # 爬取完成后最大延迟关闭（秒）
# ==================================
DEVICE_FILE = "device_profile.json"          # 设备指纹保存路径

# 【新增】大模型搜索词生成配置
DEEPSEEK_API_KEY =         # DeepSeek API Key
MAX_CORE_KEYWORDS = 2                  # 最多提取的核心关键词数量
MAX_SEARCH_TERMS = 3                   # 最多生成的搜索词数量
TERM_GAP_MIN = 5                      # 不同搜索词之间最小间隔（秒）
TERM_GAP_MAX = 18                      # 不同搜索词之间最大间隔（秒）

def _load_or_create_device_profile() -> dict:
    """
    加载设备指纹
    """
    UA_POOL = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    ]
    VIEWPORT_POOL = [
        {"width": 1920, "height": 1080},
        {"width": 1600, "height": 900},
        {"width": 1440, "height": 900},
        {"width": 1366, "height": 768},
    ]

    # 已有指纹文件 → 直接复用
    if os.path.exists(DEVICE_FILE):
        try:
            with open(DEVICE_FILE, "r", encoding="utf-8") as f:
                profile = json.load(f)
            if "user_agent" in profile and "viewport" in profile:
                print(f"[INFO] 复用固定设备指纹: 视口 {profile['viewport']}, "
                      f"UA ...{profile['user_agent'][-30:]}")
                return profile
        except Exception:
            print("[WARN] 设备指纹文件损坏，重新生成")

    # 首次运行 → 随机生成一次并永久保存
    profile = {
        "user_agent": random.choice(UA_POOL),
        "viewport": random.choice(VIEWPORT_POOL),
        "color_scheme": random.choice(["light", "dark"]),
    }
    try:
        with open(DEVICE_FILE, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 已生成并固化设备指纹 -> {DEVICE_FILE}")
    except Exception as e:
        print(f"[WARN] 保存设备指纹失败: {e}")
    return profile


def _random_delay(min_ms=500, max_ms=2000):
    """随机延迟，模拟真人操作间隔"""
    time.sleep(random.randint(min_ms, max_ms) / 1000)

class _MouseTracker:
    """记录虚拟鼠标当前位置（Playwright不提供位置查询接口，自己记账）"""
    x, y = 0, 0


def _bezier_points(x0, y0, x1, y1, steps):
    """
    生成三次贝塞尔曲线上的离散点
    """
    mid_x, mid_y = (x0 + x1) / 2, (y0 + y1) / 2
    # 控制点在中点附近随机偏移，决定弧线的弯曲方向和弧度
    offset = random.uniform(-100, 100)
    c1x = mid_x + offset
    c1y = mid_y + random.uniform(-60, 60)
    c2x = mid_x - offset * 0.5
    c2y = mid_y + random.uniform(-60, 60)
    points = []
    for i in range(steps + 1):
        t = i / steps
        # 贝塞尔曲线公式
        x = (1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * c1x + 3 * (1 - t) * t ** 2 * c2x + t ** 3 * x1
        y = (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * c1y + 3 * (1 - t) * t ** 2 * c2y + t ** 3 * y1
        points.append((x, y))
    return points


def _human_move(page, x1, y1):
    """
    拟人移动鼠标到目标点
    """
    x0, y0 = _MouseTracker.x, _MouseTracker.y
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 2:
        return
    steps = max(20, int(dist / 8))  # 距离越远步数越多，保证轨迹平滑

    overshoot_x = x1 + random.uniform(-8, 8)
    overshoot_y = y1 + random.uniform(-5, 5)
    points = _bezier_points(x0, y0, overshoot_x, overshoot_y, steps)

    for i, (px, py) in enumerate(points):
        page.mouse.move(px, py)
        if i > steps * 0.8:
            time.sleep(random.uniform(0.008, 0.02))
        else:
            time.sleep(random.uniform(0.002, 0.008))

    # 修正到精确目标点，更新位置记录
    page.mouse.move(x1, y1)
    _MouseTracker.x, _MouseTracker.y = x1, y1
    time.sleep(random.uniform(0.05, 0.15))  # 到位后的微小停顿


def _human_click(page, locator):
    """
    拟人点击元素
    """
    box = locator.bounding_box()
    if not box:
        raise RuntimeError("元素不在可视区域内，无法获取坐标")
    # 点击位置取元素内部随机点（避开边缘，真人不会精准点正中心）
    tx = box["x"] + box["width"] * random.uniform(0.3, 0.7)
    ty = box["y"] + box["height"] * random.uniform(0.3, 0.7)

    _human_move(page, tx, ty)
    time.sleep(random.uniform(0.1, 0.4))   # 点击前的确认停顿
    page.mouse.down()
    time.sleep(random.uniform(0.05, 0.15))  # 按住时长（真人约80-120ms）
    page.mouse.up()


def _timestamp() -> str:
    """返回时间戳字符串"""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _save_failure(page, label: str):
    """保存失败现场截图与HTML"""
    try:
        os.makedirs(FAILURE_DIR, exist_ok=True)
        ts = _timestamp()
        ss_path = os.path.join(FAILURE_DIR, f"{label}_{ts}.png")
        html_path = os.path.join(FAILURE_DIR, f"{label}_{ts}.html")
        page.screenshot(path=ss_path, full_page=True)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(page.content())
        print(f"[DEBUG] 失败现场已保存: {ss_path}, {html_path}")
    except Exception as e:
        print(f"[WARN] 保存失败现场出错: {e}")


def _safe_load_cookies(context) -> bool:
    """安全加载Cookie，文件损坏时自动忽略"""
    if not os.path.exists(COOKIE_FILE):
        return False
    try:
        with open(COOKIE_FILE, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if not isinstance(cookies, list):
            print(f"[WARN] Cookie文件格式异常，忽略")
            return False
        context.add_cookies(cookies)
        print(f"[INFO] 已加载 {len(cookies)} 条Cookie")
        return True
    except json.JSONDecodeError:
        print(f"[WARN] Cookie文件JSON损坏，删除并重新登录")
        try:
            os.remove(COOKIE_FILE)
        except OSError:
            pass
        return False
    except Exception as e:
        print(f"[WARN] 加载Cookie失败: {e}")
        return False


def _safe_save_cookies(context):
    """安全保存Cookie"""
    try:
        cookies = context.cookies()
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
        print(f"[INFO] Cookie已保存 ({len(cookies)} 条) -> {COOKIE_FILE}")
    except Exception as e:
        print(f"[WARN] 保存Cookie失败: {e}")


def _goto_with_retry(page, url: str, retries: int = MAX_RETRY, timeout: int = GOTO_TIMEOUT):
    """
    带重试的页面导航
    """
    for attempt in range(1, retries + 1):
        try:
            print(f"[INFO] 正在打开: {url} (第{attempt}次尝试)")
            response = page.goto(url, wait_until="commit", timeout=timeout)
            if response is None:
                print(f"[WARN] 导航返回None，可能为内部跳转")
            else:
                print(f"[INFO] 收到响应 HTTP {response.status}")
                if response.status >= 400:
                    print(f"[WARN] HTTP状态码异常: {response.status}")
            # commit之后再尝试等DOM就绪，等不到也不致命
            try:
                page.wait_for_load_state("domcontentloaded", timeout=READY_TIMEOUT)
                print(f"[INFO] DOM已就绪")
            except PlaywrightTimeout:
                print(f"[WARN] DOM就绪等待超时，尝试继续")
            print(f"[INFO] 页面打开成功: {url}")
            return True
        except PlaywrightTimeout:
            print(f"[WARN] 打开超时 ({attempt}/{retries})")
            if attempt == retries:
                print(f"[ERROR] ❌ 已达最大重试次数，页面打开失败")
                raise
            _random_delay(1000, 3000)
        except TargetClosedError:
            print(f"[ERROR] 页面已关闭，无法继续")
            raise
        except Exception as e:
            print(f"[WARN] 导航异常: {str(e)[:50]}... ({attempt}/{retries})")
            if attempt == retries:
                print(f"[ERROR] ❌ 重试耗尽，页面打开失败")
                raise
            _random_delay(1000, 3000)
    return False


def _wait_ready(page, selectors: list, timeout: int = READY_TIMEOUT) -> bool:
    """
    等待任一目标元素出现即认为页面就绪
    全部没等到只告警不抛错（页面可能只是加载慢，后续操作再兜底）
    """
    per_sel = max(3000, timeout // len(selectors))
    for sel in selectors:
        try:
            page.locator(sel).first.wait_for(state="visible", timeout=per_sel)
            print(f"[INFO] 页面就绪 (命中: {sel})")
            return True
        except Exception:
            continue
    print(f"[WARN] 未等到目标元素，页面可能仍在加载，继续执行")
    return False


def _is_logged_in(page) -> bool:
    """
    检测登录状态
    """
    for attempt in range(1, 4):
        # 先找【登录】按钮，找到 = 明确未登录
        try:
            login_btn = page.locator("#login-btn").first
            if login_btn.is_visible(timeout=3000):
                print("[INFO] 检测到侧边栏【登录】按钮 (#login-btn)，判定未登录")
                return False
        except Exception:
            pass

        # 没找到按钮，先确认侧边栏已经渲染出来，再下"已登录"的结论
        try:
            page.locator(".side-bar-component").first.wait_for(
                state="visible", timeout=3000
            )
            print("[INFO] 侧边栏已渲染且无【登录】按钮，判定已登录")
            return True
        except Exception:
            print(f"[WARN] 侧边栏尚未渲染，页面可能仍在加载 (第{attempt}次重试)...")
            _random_delay(1500, 2500)

    # 多次重试后仍无法确认，按未登录处理
    print("[WARN] 多次检测仍无法确认登录状态，按未登录处理")
    return False


def _perform_search(page, keyword: str) -> bool:
    """
    执行搜索，优先URL直跳，失败则回退到UI输入框
    """
    # 搜索结果就绪的判定元素
    result_selectors = [
        "section.note-item",
        ".feeds-page",
        '[class*="note-item"]',
        'a[href*="/search_result/"]',
    ]

    # 策略1: URL直跳（最稳定）
    try:
        print(f"[INFO] 使用URL直跳搜索: {keyword}")
        encoded = quote(keyword)
        search_url = (
            f"https://www.xiaohongshu.com/search_result"
            f"?keyword={encoded}&source=web_search_result_notes"
        )
        _goto_with_retry(page, search_url)
        _wait_ready(page, result_selectors)
        return True

    except Exception as e:
        print(f"[ERROR] URL直跳失败: {e}")
        _save_failure(page, "search_url_failed")

    # 策略2: UI输入框回退（URL被拦截时使用）
    try:
        print(f"[INFO] 回退到UI搜索框输入")
        input_sels = [
            'input[placeholder*="搜索"]',
            "#global-search-box",
            'input[type="search"]',
            'input[class*="search"]',
        ]
        search_input = None
        for sel in input_sels:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=3000):
                search_input = loc
                break

        if search_input is None:
            raise RuntimeError("未找到搜索输入框")

        search_input.click()
        _random_delay(300, 800)
        search_input.fill(keyword)
        _random_delay(200, 600)
        page.keyboard.press("Enter")
        # 同样不用networkidle，等结果元素出现
        _wait_ready(page, result_selectors)
        print("[INFO] UI搜索完成")
        return True
    except Exception as e2:
        print(f"[ERROR] UI搜索也失败: {e2}")
        _save_failure(page, "search_ui_failed")
        return False


def _close_post_detail(page) -> bool:
    """
    关闭帖子详情页
    """
    close_selectors = [
        ".close-circle",   # 视频笔记的圆形关闭按钮
        ".close-box",      # 图文笔记的方形关闭按钮
    ]

    for sel in close_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible(timeout=2000):
                print(f"[INFO] 找到关闭按钮: {sel}，正在拟人移动鼠标...")
                _human_click(page, btn)   # 贝塞尔轨迹移动 + 停顿 + 按下/抬起
                print(f"[INFO] 已拟人点击关闭按钮 ({sel})")
                _random_delay(500, 1000)

                # 验证弹层真的关掉了（按钮消失 = 关闭成功）
                try:
                    page.locator(sel).first.wait_for(state="hidden", timeout=3000)
                    print(f"[INFO] 帖子详情页已关闭")
                except PlaywrightTimeout:
                    print(f"[WARN] 点击后按钮仍在，可能未关闭成功")
                return True
        except Exception as e:
            print(f"[WARN] 选择器 {sel} 尝试失败: {str(e)[:60]}")
            continue

    # 兜底：按 ESC 键（小红书原生支持 ESC 关闭弹层）
    try:
        print("[INFO] 未找到关闭按钮，按 ESC 键兜底关闭")
        page.keyboard.press("Escape")
        _random_delay(800, 1500)
        return True
    except Exception as e:
        print(f"[WARN] ESC 关闭失败: {e}")

    return False

def _extract_post_content(page) -> dict:
    """
    提取当前打开的帖子详情页内容
    """
    result = {
        "title": "",
        "content": "",
        "author": "",
        "author_link": "",
        "publish_date": "",
        "tags": [],
        "like_count": "",
        "collect_count": "",
        "comment_count": "",
        "url": page.url,
    }

    def _get_text(selector: str) -> str:
        """安全取元素文本，取不到返回空串"""
        try:
            loc = page.locator(selector).first
            if loc.count() > 0:
                return loc.inner_text(timeout=3000).strip()
        except Exception:
            pass
        return ""

    # 基本信息
    result["title"] = _get_text("#detail-title")
    result["content"] = _get_text("#detail-desc .note-text")
    result["author"] = _get_text(".author-container .username")
    result["publish_date"] = _get_text(".bottom-container .date")

    # 作者主页链接
    try:
        link = page.locator(".author-container a[href*='/user/profile/']").first
        if link.count() > 0:
            href = link.get_attribute("href", timeout=3000) or ""
            if href.startswith("/"):
                href = "https://www.xiaohongshu.com" + href
            result["author_link"] = href
    except Exception:
        pass

    # 话题标签（正文里 #xxx 是一个个 a.tag）
    try:
        tags = page.locator("#detail-desc a.tag").all_inner_texts()
        result["tags"] = [t.strip() for t in tags if t.strip()]
    except Exception:
        pass


    try:
        page.locator(".engage-bar-container .like-wrapper .count").first.wait_for(
            state="visible", timeout=3000
        )
        result["like_count"] = _get_text(".engage-bar-container .like-wrapper .count")
        result["collect_count"] = _get_text(".engage-bar-container .collect-wrapper .count")
        result["comment_count"] = _get_text(".engage-bar-container .chat-wrapper .count")
    except Exception:
        print("[WARN] 互动数据未加载出来，跳过")

    return result


def _parse_reply_info(raw_text: str):
    """
    从子评论文本里解析"回复 @某人："前缀
    """
    m = re.match(r'^回复\s*@?(.+?)\s*[:：]\s*(.*)$', raw_text, re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", raw_text


def _parse_visible_comments(page) -> list:
    """
    解析当前已加载的评论，保留逻辑结构：
    每条主评论 reply_to="post"（回复帖子本身），
    它的子回复放在 replies 列表里，reply_to 记录被回复人昵称
    """
    threads = []

    def _text_of(item, selector):
        try:
            return item.locator(selector).first.inner_text(timeout=1000).strip()
        except Exception:
            return ""

    for idx, parent in enumerate(page.locator(".parent-comment").all()):
        # ---- 主评论（.parent-comment 的直接子 .comment-item）----
        main = parent.locator(":scope > .comment-item").first
        if main.count() == 0:
            continue
        main_id = f"c{idx + 1}"
        thread = {
            "id": main_id,
            "author": _text_of(main, ".author .name"),
            "content": _text_of(main, ".note-text"),
            "date": _text_of(main, ".date"),
            "like_count": _text_of(main, ".like .count"),
            "reply_to": "post",      # 主评论回复的是帖子本身
            "replies": [],
        }
        if not (thread["content"] or thread["author"]):
            continue

        # ---- 子回复（reply-container 里的 .comment-item）----
        for ri, sub in enumerate(parent.locator(".reply-container .comment-item").all()):
            raw_content = _text_of(sub, ".note-text")
            reply_to, pure_content = _parse_reply_info(raw_content)
            reply = {
                "id": f"{main_id}-{ri + 1}",
                "author": _text_of(sub, ".author .name"),
                "content": pure_content,
                "date": _text_of(sub, ".date"),
                "like_count": _text_of(sub, ".like .count"),
                # 没解析出"回复@谁"时，默认是回复主评论（小红书最常见情况）
                "reply_to": reply_to or thread["author"],
            }
            if reply["content"] or reply["author"]:
                thread["replies"].append(reply)

        threads.append(thread)
    return threads


def _extract_comments(page, max_comments: int = MAX_COMMENT_COUNT) -> list:
    """
    提取当前帖子的评论区（保留主评论/子回复的树状结构）
    max_comments 指【主评论】条数，子回复随主评论一起带出，不占名额
    评论懒加载：鼠标移到评论区上方用滚轮往下滚才会加载更多
    """
    threads = []
    try:
        page.wait_for_selector(".comments-container, .no-comments", timeout=8000)
    except PlaywrightTimeout:
        print("[WARN] 评论区未加载出来，跳过")
        return threads

    # 无评论的帖子
    try:
        if page.locator(".no-comments").first.is_visible(timeout=1000):
            print("[INFO] 该帖子暂无评论")
            return threads
    except Exception:
        pass

    # 拟人滚动加载更多评论，连续两轮没新增认为到底
    no_new_rounds = 0
    for _ in range(MAX_COMMENT_SCROLL):
        threads = _parse_visible_comments(page)
        if len(threads) >= max_comments:
            break
        try:
            scroller = page.locator(".note-scroller").first
            box = scroller.bounding_box()
            if box:
                _human_move(page, box["x"] + box["width"] * 0.7,
                            box["y"] + box["height"] * 0.6)
                page.mouse.wheel(0, random.randint(400, 700))
        except Exception as e:
            print(f"[WARN] 滚动评论区失败: {e}")
            break
        _random_delay(800, 1500)

        new_count = len(_parse_visible_comments(page))
        if new_count == len(threads):
            no_new_rounds += 1
            if no_new_rounds >= 2:
                break
        else:
            no_new_rounds = 0

    threads = threads[:max_comments]
    total_replies = sum(len(t["replies"]) for t in threads)
    print(f"[INFO] 提取到 {len(threads)} 条主评论（含 {total_replies} 条子回复）")
    return threads


def _parse_json_list(raw_text) -> list:
    """
    从大模型返回文本中稳健解析出字符串列表
    """
    if not raw_text:
        return []
    text = raw_text if isinstance(raw_text, str) else str(raw_text)
    text = text.strip()

    def _clean(items):
        result = []
        for it in items:
            s = str(it).strip().strip('"').strip("'").strip("，,")
            # 去掉 "1." "1、" "- " 这类序号前缀
            s = re.sub(r'^\d+[.、)]\s*', '', s).lstrip('-•* ').strip()
            if s:
                result.append(s)
        return result

    # 尝试1：整体就是JSON数组
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return _clean(data)
    except Exception:
        pass

    # 尝试2：从文本中提取 [...] 片段再解析
    m = re.search(r'\[.*?\]', text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, list):
                return _clean(data)
        except Exception:
            pass

    # 尝试3：按行/逗号粗暴切分
    return _clean(re.split(r'[\n,，、;；]+', text))


def extract_core_keywords(key_sentence: str, api_key: str,
                          max_keywords: int = MAX_CORE_KEYWORDS) -> list:
    """
    """
    prompt = (
        f'请从下面这句话中提取1到{max_keywords}个最核心的关键词（用于小红书搜索）。\n'
        f'要求：\n'
        f'1. 只输出JSON数组，不要输出任何其他内容，例如 ["马尔代夫", "旅游"]\n'
        f'2. 关键词要简短，通常是名词或名词短语\n\n'
        f'句子：{key_sentence}'
    )
    print(f"[LLM] 正在提取核心关键词: {key_sentence}")
    try:
        resp = call_deepseek(prompt, api_key)
        keywords = _parse_json_list(resp)
        if keywords:
            keywords = keywords[:max_keywords]
            print(f"[LLM] 核心关键词: {keywords}")
            return keywords
        print("[WARN] 大模型未返回有效关键词")
    except Exception as e:
        print(f"[WARN] 调用大模型提取关键词失败: {e}")

    # 兜底：原句去标点后作为唯一关键词
    fallback = re.sub(r'[？?！!，,。.、；;：:\s]+', '', key_sentence)
    print(f"[INFO] 兜底使用原句作为关键词: {fallback}")
    return [fallback] if fallback else [key_sentence]


def generate_search_terms(key_sentence: str, core_keywords: list,
                          api_key: str, max_terms: int = MAX_SEARCH_TERMS) -> list:
    """
    让大模型根据核心关键词+原句生成不超过max_terms个相关搜索词
    """
    kw_str = "、".join(core_keywords)
    prompt = (
        f'用户想在小红书搜索了解："{key_sentence}"\n'
        f'核心关键词：{kw_str}\n\n'
        f'请生成不超过{max_terms}个适合在小红书搜索的相关搜索词。\n'
        f'要求：\n'
        f'1. 只输出JSON数组，不要输出任何其他内容，例如 ["马尔代夫旅游攻略", "马尔代夫值得去吗"]\n'
        f'2. 搜索词要口语化，符合小红书用户的真实搜索习惯\n'
        f'3. 搜索词之间要有差异，覆盖不同角度（如攻略、避坑、费用、真实体验）'
    )
    print(f"[LLM] 正在生成相关搜索词（核心词: {kw_str}）...")
    try:
        resp = call_deepseek(prompt, api_key)
        terms = _parse_json_list(resp)
        if terms:
            # 去重（保持顺序）+ 截断到上限
            seen, unique_terms = set(), []
            for t in terms:
                if t not in seen:
                    seen.add(t)
                    unique_terms.append(t)
            terms = unique_terms[:max_terms]
            print(f"[LLM] 生成搜索词: {terms}")
            return terms
        print("[WARN] 大模型未返回有效搜索词")
    except Exception as e:
        print(f"[WARN] 调用大模型生成搜索词失败: {e}")

    # 兜底：直接搜核心关键词
    print(f"[INFO] 兜底使用核心关键词作为搜索词: {core_keywords}")
    return core_keywords if core_keywords else [key_sentence]


def _save_posts_data(all_posts_data: list, keyword: str):
    """
    保存爬取结果到本地，三种格式：
    """
    if not all_posts_data:
        print("[WARN] 没有数据可保存")
        return

    os.makedirs(DATA_DIR, exist_ok=True)
    ts = _timestamp()
    safe_kw = re.sub(r'[\\/:*?"<>|]', "_", keyword)  # 文件名去掉非法字符

    # 1. 完整JSON
    json_path = os.path.join(DATA_DIR, f"{safe_kw}_{ts}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(all_posts_data, f, ensure_ascii=False, indent=2)

    # 2. 帖子CSV
    posts_path = os.path.join(DATA_DIR, f"{safe_kw}_{ts}_posts.csv")
    post_fields = ["title", "author", "publish_date", "like_count",
                   "collect_count", "comment_count", "tags", "content",
                   "author_link", "url", "comments_extracted"]
    with open(posts_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=post_fields)
        writer.writeheader()
        for p in all_posts_data:
            row = {k: p.get(k, "") for k in post_fields}
            row["tags"] = " ".join(p.get("tags", []))
            row["comments_extracted"] = len(p.get("comments", []))
            writer.writerow(row)

    # 3. 评论CSV：一行一条评论，comment_id/parent_id 体现回复结构
    comments_path = os.path.join(DATA_DIR, f"{safe_kw}_{ts}_comments.csv")
    with open(comments_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "post_title", "comment_id", "parent_id", "reply_to",
            "comment_author", "comment_content",
            "comment_date", "comment_like_count"])
        writer.writeheader()
        for p in all_posts_data:
            for c in p.get("comments", []):
                # 主评论：parent_id = post
                writer.writerow({
                    "post_title": p.get("title", ""),
                    "comment_id": c.get("id", ""),
                    "parent_id": "post",
                    "reply_to": "post",
                    "comment_author": c.get("author", ""),
                    "comment_content": c.get("content", ""),
                    "comment_date": c.get("date", ""),
                    "comment_like_count": c.get("like_count", ""),
                })
                # 子回复：parent_id = 主评论id，reply_to = 被回复人
                for r in c.get("replies", []):
                    writer.writerow({
                        "post_title": p.get("title", ""),
                        "comment_id": r.get("id", ""),
                        "parent_id": c.get("id", ""),
                        "reply_to": r.get("reply_to", ""),
                        "comment_author": r.get("author", ""),
                        "comment_content": r.get("content", ""),
                        "comment_date": r.get("date", ""),
                        "comment_like_count": r.get("like_count", ""),
                    })

    #

    total_comments = sum(
        len(p.get("comments", [])) +
        sum(len(c.get("replies", [])) for c in p.get("comments", []))
        for p in all_posts_data
    )
    print(f"[SAVE] 已保存 {len(all_posts_data)} 个帖子、{total_comments} 条评论:")
    print(f"  - {json_path}")
    print(f"  - {posts_path}")
    print(f"  - {comments_path}")


def _open_post_by_index(page, index: int) -> bool:
    """
    打开指定索引的帖子
    """
    # 帖子定位选择器（按优先级排序）
    post_selectors = [
        "section.note-item",
        '[class*="note-item"]',
        ".note-item",
        'a[href*="/explore/"]',
        'a[href*="/discovery/"]',
        'div[class*="card"]',
        'div[class*="feed"] > div',
    ]

    # 获取所有可见的帖子元素
    all_posts = []

    for sel in post_selectors:
        try:
            locators = page.locator(sel).all()
            visible_posts = []
            for loc in locators:
                try:
                    if loc.is_visible(timeout=1000):
                        visible_posts.append(loc)
                except Exception:
                    continue
            if len(visible_posts) > index:
                all_posts = visible_posts
                used_selector = sel
                print(f"[INFO] 定位到 {len(visible_posts)} 个帖子 (选择器: {sel})")
                break
        except Exception:
            continue

    if not all_posts or len(all_posts) <= index:
        print(f"[ERROR] 帖子数量不足，需要第 {index+1} 个，实际只有 {len(all_posts) if all_posts else 0} 个")
        _save_failure(page, f"insufficient_posts_{index}")
        return False

    target_post = all_posts[index]

    # 确保帖子在可视区域内
    try:
        target_post.scroll_into_view_if_needed(timeout=5000)
        print(f"[INFO] 已滚动到第 {index+1} 个帖子")
        _random_delay(500, 1200)
    except Exception as e:
        print(f"[WARN] 滚动到帖子失败: {e}")

    # 拟人化点击打开帖子
    try:
        print(f"[INFO] 正在拟人点击第 {index+1} 个帖子...")
        _human_click(page, target_post)
        print(f"[INFO] 已点击第 {index+1} 个帖子")

        # 等待帖子详情页加载
        detail_selectors = [
            'div[class*="detail"]',
            'div[class*="note-content"]',
            'section[class*="content"]',
            'div[class*="interaction"]',
            'div[class*="author"]',
        ]
        _wait_ready(page, detail_selectors)
        _random_delay(1500, 3000)
        print(f"[INFO] 第 {index+1} 个帖子详情页已加载")
        return True

    except Exception as e:
        print(f"[ERROR] 点击打开第 {index+1} 个帖子失败: {e}")
        _save_failure(page, f"click_post_{index}_failed")
        return False


def _open_multiple_posts(page, count: int = OPEN_POST_COUNT,
                         max_comments: int = MAX_COMMENT_COUNT,
                         keyword: str = None):
    """
    自动打开N个帖子，打开第n+1个前先关闭第n个，帖子间随机间隔

    返回成功打开的帖子数量
    """
    opened_count = 0
    all_posts_data = []

    print("=" * 60)
    print(f"[ACTION] 开始自动打开 {count} 个帖子")
    print(f"[CONFIG] 帖子间隔: {POST_INTERVAL_MIN}~{POST_INTERVAL_MAX} 秒")
    print("=" * 60)

    for i in range(count):
        print(f"\n[STEP {i+1}/{count}] 正在打开第 {i+1} 个帖子...")

        # 打开第i个帖子
        success = _open_post_by_index(page, i)

        if success:
            opened_count += 1
            print(f"[SUCCESS] 第 {i+1} 个帖子打开成功")

            # 提取帖子内容
            post_data = _extract_post_content(page)
            print(f"[DATA] 标题: {post_data['title']}")
            print(f"[DATA] 作者: {post_data['author']} | 日期: {post_data['publish_date']}")
            print(
                f"[DATA] 点赞: {post_data['like_count']} | 收藏: {post_data['collect_count']} | 评论: {post_data['comment_count']}")
            print(f"[DATA] 话题: {' '.join(post_data['tags'])}")
            print(f"[DATA] 正文前100字: {post_data['content'][:100]}...")
            # 提取评论区
            # 提取评论区
            post_data["comments"] = _extract_comments(page, max_comments)
            all_posts_data.append(post_data)  # 收集起来，后面可导出

            # 10%概率来个长停顿
            if random.random() < 0.1:
                long_pause = random.uniform(20, 40)
                print(f"[WAIT] 模拟深度浏览，停留 {long_pause:.1f} 秒")
                time.sleep(long_pause)

            # 如果不是最后一个帖子：等待随机间隔后关闭当前帖子
            if i < count - 1:
                interval = random.uniform(POST_INTERVAL_MIN, POST_INTERVAL_MAX)
                print(f"[WAIT] 等待 {interval:.1f} 秒后关闭第 {i+1} 个帖子...")
                time.sleep(interval)

                # 关闭当前帖子，为打开下一个做准备
                print(f"[ACTION] 正在关闭第 {i+1} 个帖子...")
                closed = _close_post_detail(page)
                if closed:
                    print(f"[INFO] 第 {i+1} 个帖子已关闭，返回搜索结果列表")
                else:
                    print(f"[WARN] 关闭第 {i+1} 个帖子失败，尝试兜底返回搜索页")
                    # 兜底：直接跳转回搜索页
                    try:
                        encoded = quote(keyword or KEY_SENTENCE)
                        search_url = (
                            f"https://www.xiaohongshu.com/search_result"
                            f"?keyword={encoded}&source=web_search_result_notes"
                        )
                        _goto_with_retry(page, search_url)
                        _wait_ready(page, [
                            "section.note-item",
                            '[class*="note-item"]',
                        ])
                        _random_delay(1000, 2000)
                        print(f"[INFO] 已通过URL返回搜索页")
                    except Exception as e:
                        print(f"[ERROR] 返回搜索页失败: {e}")
                        break

                # 关闭后稍作停顿，确保页面稳定
                _random_delay(800, 1500)
            else:
                # 最后一个帖子，保持打开状态
                print(f"[INFO] 最后一个帖子（第 {i+1} 个），保持打开状态")
        else:
            print(f"[FAIL] 第 {i+1} 个帖子打开失败，跳过")
            # 尝试关闭可能残留的详情页，确保回到列表
            _close_post_detail(page)

    print("\n" + "=" * 60)
    print(f"[SUMMARY] 成功打开 {opened_count}/{count} 个帖子")
    print("=" * 60)
    # return opened_count
    return opened_count, all_posts_data


def _close_browser_and_exit(browser, context):
    """
    爬取完成后随机延时，然后关闭浏览器并终止程序
    """
    # 随机延时
    delay = random.uniform(CLOSE_DELAY_MIN, CLOSE_DELAY_MAX)
    print(f"\n[WAIT] 爬取完成，随机延时 {delay:.1f} 秒后关闭浏览器...")
    time.sleep(delay)

    # 保存Cookie
    if context:
        try:
            _safe_save_cookies(context)
        except Exception as e:
            print(f"[WARN] 最终保存Cookie失败: {e}")

    # 关闭上下文
    if context:
        try:
            context.close()
            print("[INFO] 上下文已关闭")
        except Exception as e:
            print(f"[WARN] 关闭上下文出错: {e}")

    # 关闭浏览器
    if browser:
        try:
            browser.close()
            print("[INFO] 浏览器已关闭")
        except Exception as e:
            print(f"[WARN] 关闭浏览器出错: {e}")

    print("[INFO] 程序结束")
    # 终止程序
    import sys
    sys.exit(0)


def search_xiaohongshu(keyword: str = None, headless: bool = False,
                        open_count: int = None,
                        interval_min: float = None, interval_max: float = None,
                        max_comments: int = None,
                        close_delay_min: float = None, close_delay_max: float = None,
                        api_key: str = None):
    """
    主入口：高鲁棒性小红书搜索 + 自动打开N个帖子
    """
    keyword = keyword or KEY_SENTENCE
    open_count = open_count if open_count is not None else OPEN_POST_COUNT

    # 动态调整间隔配置
    global POST_INTERVAL_MIN, POST_INTERVAL_MAX
    if interval_min is not None:
        POST_INTERVAL_MIN = interval_min
    if interval_max is not None:
        POST_INTERVAL_MAX = interval_max

    global MAX_COMMENT_COUNT
    if max_comments is not None:
        MAX_COMMENT_COUNT = max_comments

    # 动态调整关闭延时配置
    global CLOSE_DELAY_MIN, CLOSE_DELAY_MAX
    if close_delay_min is not None:
        CLOSE_DELAY_MIN = close_delay_min
    if close_delay_max is not None:
        CLOSE_DELAY_MAX = close_delay_max

    os.makedirs(FAILURE_DIR, exist_ok=True)

    with sync_playwright() as p:
        browser = None
        context = None
        page = None
        try:
            # ==================== 浏览器启动配置（防检测 + 稳定）====================
            launch_options = {
                "headless": headless,
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-popup-blocking",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--start-maximized",
                ],
            }

            try:
                browser = p.chromium.launch(**launch_options, channel="chrome")
                print("[INFO] 使用系统Chrome启动")
            except Exception as e:
                print(f"[WARN] 系统Chrome启动失败({e})，降级到Chromium...")
                browser = p.chromium.launch(**launch_options)

            # ========== 创建上下文（固定设备指纹 + 反检测） ==========
            device = _load_or_create_device_profile()
            context = browser.new_context(
                viewport=device["viewport"],
                user_agent=device["user_agent"],
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                geolocation={
                    "latitude": round(random.uniform(39.85, 39.95), 4),
                    "longitude": round(random.uniform(116.35, 116.45), 4),
                }, # type: ignore
                permissions=["geolocation"],
                color_scheme=device.get("color_scheme", "light"),
            )

            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5]
                });
                window.chrome = { runtime: {} };
            """)

            page = context.new_page()
            page.set_default_timeout(READY_TIMEOUT)

            start_x, start_y = random.randint(200, 800), random.randint(200, 500)
            page.mouse.move(start_x, start_y)
            _MouseTracker.x, _MouseTracker.y = start_x, start_y

            _safe_load_cookies(context)

            _goto_with_retry(page, "https://www.xiaohongshu.com")
            _wait_ready(page, [
                'input[placeholder*="搜索"]',
                "section.note-item",
                ".feeds-page",
                "#global-search-box",
            ])
            # 兜底：信息流没渲染出来就刷新一次
            try:
                page.wait_for_selector("section.note-item", timeout=15000)
            except PlaywrightTimeout:
                print("[WARN] 首页信息流未加载，刷新重试")
                page.reload(wait_until="commit", timeout=GOTO_TIMEOUT)
                _random_delay(2000, 4000)

            _random_delay(2000, 4000)

            logged_in = False
            try:
                logged_in = _is_logged_in(page)
            except Exception as e:
                print(f"[WARN] 登录检测异常: {e}")

            if not logged_in:
                print("-" * 50)
                print("[ACTION] 未登录，请在小红书页面手动扫码/登录")
                print("-" * 50)
                # 循环确认：回车后重新校验登录态，没登录上就一直等
                while True:
                    try:
                        input(">>> 登录完成后，按回车键继续...")
                    except KeyboardInterrupt:
                        print("\n[INFO] 用户中断，退出")
                        return
                    _random_delay(1000, 2000)
                    if _is_logged_in(page):
                        print("[INFO] 登录状态确认成功")
                        break
                    print("[WARN] 仍未检测到登录态，请确认扫码后已在手机上确认登录")
                _safe_save_cookies(context)
            else:
                print("[INFO] 已处于登录状态，跳过手动确认")

            # ========== 大模型生成搜索词 ==========
            api_key = api_key or DEEPSEEK_API_KEY
            core_keywords = extract_core_keywords(keyword, api_key)
            search_terms = generate_search_terms(keyword, core_keywords, api_key)
            print(f"[INFO] 本次共 {len(search_terms)} 个搜索词: {search_terms}")

            # ========== 逐个搜索词执行：搜索 → 打开N个帖子 → 保存 ==========
            total_opened = 0
            for term_idx, term in enumerate(search_terms, 1):
                print("\n" + "#" * 60)
                print(f"[TERM {term_idx}/{len(search_terms)}] 当前搜索词: {term}")
                print("#" * 60)

                _perform_search(page, term)
                _random_delay(2000, 4000)

                opened, all_posts_data = _open_multiple_posts(
                    page, open_count, keyword=term
                )
                total_opened += opened
                _save_posts_data(all_posts_data, term)

                # 搜索词之间随机间隔，降低操作频率
                if term_idx < len(search_terms):
                    gap = random.uniform(TERM_GAP_MIN, TERM_GAP_MAX)
                    print(f"[WAIT] 等待 {gap:.1f} 秒后搜索下一个词...")
                    time.sleep(gap)

            print("\n" + "-" * 50)
            print(f"[SUCCESS] 全部搜索词执行完毕，共成功打开 {total_opened} 个帖子")
            print("-" * 50)

            # ========== 爬取完成后随机延时关闭浏览器 ==========
            _close_browser_and_exit(browser, context)

        except Exception as e:
            print(f"\n[CRITICAL] 运行异常: {e}")
            print(traceback.format_exc())
            if page:
                _save_failure(page, "critical_error")
            # 异常时也要尝试关闭浏览器
            _close_browser_and_exit(browser, context)


if __name__ == "__main__":
    search_xiaohongshu(keyword=KEY_SENTENCE, headless=HEADLESS,
                       api_key=DEEPSEEK_API_KEY)
