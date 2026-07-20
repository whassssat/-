
import concurrent.futures
from openai import OpenAI


def call_deepseek(prompt, api_key, model="deepseek-v4-pro"):
    """
    单线程调用 DeepSeek API
    """
    client = OpenAI(
        api_key=api_key,
        base_url="https://api.deepseek.com"
    )

    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "user", "content": prompt},
        ],
        stream=False,
        reasoning_effort="high",
        extra_body={"thinking": {"type": "enabled"}}
    )

    result = response.choices[0].message.content
    print(f"[完成] prompt: {prompt[:30]}... -> 结果: {result[:50]}...")
    return result


def call_deepseek_multi(prompts, api_key, model="deepseek-v4-pro", max_workers=5):
    """
    多线程批量调用 DeepSeek API

    参数:
        prompts: list[str] - 多个 prompt 列表
        api_key: str - API 密钥
        model: str - 模型名称
        max_workers: int - 最大并发线程数，默认5

    返回:
        list[str] - 与 prompts 顺序对应的结果列表
    """
    results = [None] * len(prompts)  # 预分配，保持顺序

    def worker(idx_prompt):
        idx, prompt = idx_prompt
        try:
            result = call_deepseek(prompt, api_key, model)
            results[idx] = result
        except Exception as e:
            print(f"[错误] 第 {idx} 个请求失败: {e}")
            results[idx] = f"[ERROR] {str(e)}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # 提交所有任务，保留原始索引以保持顺序
        list(executor.map(worker, enumerate(prompts)))

    return results


# ==================== 使用示例 ====================
if __name__ == '__main__':
    api_key =

    # 多个 prompt 示例
    prompts = [
        '你是谁',
        'Python 是什么',
        '1+1等于几',
        '写一首关于夏天的诗',
        '解释什么是多线程',
    ]

    print(f"开始批量调用，共 {len(prompts)} 个请求，并发数: 3")
    results = call_deepseek_multi(prompts, api_key, max_workers=3)

    print("\n========== 最终结果 ==========")
    for i, (prompt, result) in enumerate(zip(prompts, results)):
        print(f"[{i}] prompt: {prompt}")
        print(f"    result: {result[:80]}...")
        print()