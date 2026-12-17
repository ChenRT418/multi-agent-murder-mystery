"""百炼官方价格表 + 每局费用预估（token/费用看板用）。

价格来源：阿里云百炼官方价目表
https://help.aliyun.com/zh/model-studio/model-pricing
核对时间：2026-11-23（华北2（北京）地域原价）。
活动价、免费额度、缓存命中价、Batch 半价一律不算——费用是
“按官方原价预估”，页面上也这样标注。

阶梯计价的模型（qwen3.7-plus / qwen3-vl-plus / glm-5.1）取最低一档；
单次请求超档时实际费用会更高，属预估误差。
deepseek-v4.1-flash 有忙闲时价，取忙时价（保守估算）。

价格表是常量配置：调价时只改这里，不要把单价散落在前端或别处。
表里没有的模型不编价格：费用返回 partial，页面显示“价格未录入”。
"""

PRICE_SOURCE = "阿里云百炼官方价目表"
PRICE_URL = "https://help.aliyun.com/zh/model-studio/model-pricing"
PRICE_CHECKED = "2026-11-23"
PRICE_REGION = "华北2（北京）原价"
PRICE_NOTE = "按百炼官方原价预估，不含活动价、免费额度、缓存折扣与 Batch 折扣"

# 文本模型：每百万 token 的输入 / 输出单价（元）。
# tier 备注：阶梯计价，取最低一档。
TEXT_PRICES = {
    "glm-5.3": {"input": 8.0, "output": 28.0},
    "glm-5.2": {"input": 8.0, "output": 28.0},
    "glm-5.3-prime": {"input": 16.0, "output": 56.0},
    "glm-5.1": {"input": 6.0, "output": 24.0,
                "tier": "0<Token≤32K 档"},
    "glm-5.3-flash": {"input": 0.8, "output": 2.8},
    "qwen3.7-plus": {"input": 2.0, "output": 8.0,
                     "tier": "0<Token≤256K 档"},
    "qwen3.8-flash": {"input": 0.8, "output": 2.7},
    "qwen3.8-max": {"input": 12.0, "output": 36.0},
    "qwen3-vl-plus": {"input": 1.0, "output": 10.0,
                      "tier": "0<Token≤32K 档"},
    "qwen-vl-ocr": {"input": 0.3, "output": 0.5},
    "qwen3.5-ocr": {"input": 0.5, "output": 2.0},
    "deepseek-v4.1-flash": {"input": 2.0, "output": 8.0,
                            "tier": "忙时价（闲时 1/4 元）"},
}

# 生图模型：按成功张数计费（元/张），与分辨率无关。
IMAGE_PRICES = {
    "wan2.7-image": {"per_image": 0.20},
    "wan2.7-image-pro": {"per_image": 0.50},
    "wan2.2-t2i-flash": {"per_image": 0.14},
}


def price_table():
    """给管理页的价格表接口：单价 + 来源 + 核对时间。"""
    return {
        "source": PRICE_SOURCE,
        "url": PRICE_URL,
        "checked": PRICE_CHECKED,
        "region": PRICE_REGION,
        "note": PRICE_NOTE,
        "text": {m: {"input_per_1m": v["input"],
                     "output_per_1m": v["output"],
                     "tier": v.get("tier", "")}
                 for m, v in TEXT_PRICES.items()},
        "image": {m: {"per_image": v["per_image"]}
                  for m, v in IMAGE_PRICES.items()},
    }


def _model_cost(model, entry):
    """单个模型的费用。

    返回 (cost_cny | None, estimated_split, priced)。
    有输入/输出拆分时精确算；只有总量时按 (输入价+输出价)/2 混合估算，
    并标记 estimated_split；表里没有的模型不编价，返回 None。
    """
    price = TEXT_PRICES.get(model)
    if price is None:
        return None, False, False
    calls = int(entry.get("calls") or 0)
    pt = int(entry.get("prompt_tokens") or 0)
    ct = int(entry.get("completion_tokens") or 0)
    tt = int(entry.get("total_tokens") or entry.get("tokens") or 0)
    if calls == 0 and tt == 0:
        return 0.0, False, True
    if pt or ct:
        cost = (pt * price["input"] + ct * price["output"]) / 1_000_000
        return round(cost, 4), False, True
    # 无拆分：总量按输入输出均价估算，并标记。
    blended = (price["input"] + price["output"]) / 2.0
    return round(tt * blended / 1_000_000, 4), True, True


def estimate_cost(usage):
    """按用量估算费用。

    usage 是 llm.normalize_usage() 后的结构（旧存档缺拆分也能算）。
    返回：总费用、按模型明细、生图费用、是否完整、有无估算。
    """
    usage = usage or {}
    by_model = usage.get("by_model") or {}
    out_models = {}
    total = 0.0
    complete = True
    has_split = True
    estimated_split = False
    unknown = []
    for model in sorted(by_model):
        entry = by_model[model] or {}
        cost, est, priced = _model_cost(model, entry)
        if not priced:
            complete = False
            unknown.append(model)
        if est:
            estimated_split = True
        if not (int(entry.get("prompt_tokens") or 0)
                or int(entry.get("completion_tokens") or 0)):
            if int(entry.get("total_tokens") or entry.get("tokens") or 0):
                has_split = False
        if cost is not None:
            total += cost
        out_models[model] = {
            "calls": int(entry.get("calls") or 0),
            "prompt_tokens": int(entry.get("prompt_tokens") or 0),
            "completion_tokens": int(entry.get("completion_tokens") or 0),
            "total_tokens": int(entry.get("total_tokens")
                                or entry.get("tokens") or 0),
            "cost_cny": cost,
            "estimated_split": est,
            "priced": priced,
        }
    images = usage.get("images") or {}
    img_by_model = images.get("by_model") or {}
    img_count = int(images.get("count") or 0)
    img_cost = 0.0
    img_detail = {}
    for model in sorted(img_by_model):
        n = int((img_by_model[model] or {}).get("count") or 0)
        price = IMAGE_PRICES.get(model)
        c = round(n * price["per_image"], 4) if price else None
        if price is None:
            complete = False
            if model not in unknown:
                unknown.append(model)
        elif c is not None:
            img_cost += c
        img_detail[model] = {"count": n, "cost_cny": c,
                             "priced": price is not None}
    if img_count == 0 and not img_detail:
        img_detail = {}
    return {
        "cost_cny": round(total + img_cost, 4),
        "text_cost_cny": round(total, 4),
        "image_cost_cny": round(img_cost, 4),
        "complete": complete,
        "has_split": has_split,
        "estimated_split": estimated_split,
        "unknown_models": sorted(unknown),
        "by_model": out_models,
        "images": {"count": img_count, "cost_cny": round(img_cost, 4),
                   "by_model": img_detail},
        "note": PRICE_NOTE,
    }
