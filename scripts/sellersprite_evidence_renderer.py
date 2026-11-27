#!/usr/bin/env python3
"""Deterministic Semantic rendering for SellerSprite MCP responses.

The runtime MCP schema remains the source of truth for request parameters.
This module describes response meaning only: tool capability, business shape,
entity type and a lossless Markdown representation for the report model.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from fastmoss_evidence_renderer import (
    PROFILE_DISTRIBUTION,
    PROFILE_ENTITY,
    PROFILE_GENERIC,
    PROFILE_RECORDS,
    PROFILE_REFERENCE,
    PROFILE_RELATIONSHIP,
    PROFILE_TREND,
    RenderedEvidenceDocument,
    RenderedToolEvidence,
    SemanticToolRenderer,
    ToolRenderSpec,
    business_leaf_paths,
    localize_semantic_value,
)
from json_to_markdown import json_to_markdown


@dataclass(frozen=True)
class SellerSpriteToolSemantic:
    capability: str
    profile: str
    entity_type: str


def _spec(capability: str, profile: str, entity_type: str) -> SellerSpriteToolSemantic:
    return SellerSpriteToolSemantic(capability, profile, entity_type)


SELLERSPRITE_TOOL_SEMANTICS: dict[str, SellerSpriteToolSemantic] = {
    # Keyword and cross-category discovery.
    "aba_research_weekly": _spec("keyword_discovery", PROFILE_RECORDS, "keyword"),
    "aba_research_monthly": _spec("keyword_discovery", PROFILE_RECORDS, "keyword"),
    "keyword_research": _spec("keyword_discovery", PROFILE_RECORDS, "keyword"),
    "keyword_miner": _spec("keyword_discovery", PROFILE_RECORDS, "keyword"),
    "market_research": _spec("market_discovery", PROFILE_RECORDS, "category"),
    "product_node": _spec("category_resolution", PROFILE_REFERENCE, "category"),
    "product_research": _spec("product_discovery", PROFILE_RECORDS, "asin"),
    "competitor_lookup": _spec("product_discovery", PROFILE_RECORDS, "asin"),

    # Keyword and demand trends.
    "keyword_research_trends": _spec("trend_validation", PROFILE_TREND, "keyword"),
    "aba_research_trend": _spec("trend_validation", PROFILE_TREND, "keyword"),
    "google_trend": _spec("trend_validation", PROFILE_TREND, "keyword"),

    # Node-level distributions and concentration structures.
    "market_ebc_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_price_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_ratings_count_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_listing_date_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_product_demand_trend": _spec("market_validation", PROFILE_TREND, "category"),
    "market_product_concentration": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_brand_concentration": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_listing_trend_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_research_statistics": _spec("market_validation", PROFILE_ENTITY, "category"),
    "market_rating_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_seller_country_distribution": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_seller_type_concentration": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),
    "market_seller_concentration": _spec("market_validation", PROFILE_DISTRIBUTION, "category"),

    # ASIN details and time series.
    "asin_detail": _spec("asin_detail", PROFILE_ENTITY, "asin"),
    "asin_detail_with_coupon_trend": _spec("asin_detail", PROFILE_TREND, "asin"),
    "asin_sales_trend": _spec("asin_detail", PROFILE_TREND, "asin"),
    "asin_prediction": _spec("asin_detail", PROFILE_TREND, "asin"),
    "asin_coupon_trend": _spec("asin_detail", PROFILE_TREND, "asin"),
    "keepa_info": _spec("asin_detail", PROFILE_TREND, "asin"),
    "bsr_prediction": _spec("asin_detail", PROFILE_TREND, "category"),
    "review": _spec("asin_review", PROFILE_RECORDS, "review"),

    # Traffic structures and ASIN relationships.
    "traffic_keyword_stat": _spec("asin_traffic", PROFILE_ENTITY, "asin"),
    "traffic_listing_stat": _spec("asin_traffic", PROFILE_DISTRIBUTION, "asin"),
    "traffic_extend": _spec("asin_traffic", PROFILE_RECORDS, "keyword"),
    "keyword_order": _spec("asin_traffic", PROFILE_RECORDS, "keyword"),
    "traffic_source": _spec("asin_traffic", PROFILE_RELATIONSHIP, "asin"),
    "traffic_keyword": _spec("asin_traffic", PROFILE_RECORDS, "keyword"),
    "traffic_listing": _spec("asin_traffic", PROFILE_RELATIONSHIP, "asin"),

    # Trademark reference data.
    "trademark_country_list": _spec("trademark", PROFILE_REFERENCE, "trademark"),
    "trademark_list": _spec("trademark", PROFILE_RECORDS, "trademark"),
    "trademark_stats": _spec("trademark", PROFILE_DISTRIBUTION, "trademark"),
    "trademark_detail": _spec("trademark", PROFILE_ENTITY, "trademark"),
}

SELLERSPRITE_TOOL_TITLES: dict[str, str] = {
    "aba_research_weekly": "亚马逊品牌分析周度关键词榜",
    "aba_research_monthly": "亚马逊品牌分析月度关键词榜",
    "keyword_research": "关键词研究结果",
    "keyword_miner": "关键词挖掘结果",
    "market_research": "市场研究结果",
    "product_node": "商品类目节点",
    "product_research": "商品研究样本",
    "competitor_lookup": "亚马逊商品竞品样本",
    "keyword_research_trends": "关键词趋势",
    "aba_research_trend": "亚马逊品牌分析关键词趋势",
    "google_trend": "谷歌搜索趋势",
    "market_ebc_distribution": "市场图文详情分布",
    "market_price_distribution": "市场价格分布",
    "market_ratings_count_distribution": "市场评分数量分布",
    "market_listing_date_distribution": "市场上架日期分布",
    "market_product_demand_trend": "市场商品需求趋势",
    "market_product_concentration": "市场商品集中度",
    "market_brand_concentration": "市场品牌集中度",
    "market_listing_trend_distribution": "市场上架趋势分布",
    "market_research_statistics": "市场研究统计",
    "market_rating_distribution": "市场评分分布",
    "market_seller_country_distribution": "市场卖家国家分布",
    "market_seller_type_concentration": "市场卖家类型集中度",
    "market_seller_concentration": "市场卖家集中度",
    "asin_detail": "亚马逊商品详情",
    "asin_detail_with_coupon_trend": "亚马逊商品详情与优惠趋势",
    "asin_sales_trend": "亚马逊商品销量趋势",
    "asin_prediction": "亚马逊商品销量预测",
    "asin_coupon_trend": "亚马逊商品优惠趋势",
    "keepa_info": "商品历史趋势",
    "bsr_prediction": "亚马逊类目销量排名预测",
    "review": "商品评论样本",
    "traffic_keyword_stat": "亚马逊商品关键词流量统计",
    "traffic_listing_stat": "亚马逊商品关联流量统计",
    "traffic_extend": "流量关键词扩展",
    "keyword_order": "关键词自然排名",
    "traffic_source": "亚马逊商品流量来源",
    "traffic_keyword": "亚马逊商品流量关键词",
    "traffic_listing": "亚马逊商品关联流量商品",
    "trademark_country_list": "商标国家参考",
    "trademark_list": "商标检索结果",
    "trademark_stats": "商标统计分布",
    "trademark_detail": "商标详情",
}
SELLERSPRITE_V1_TOOL_NAMES = frozenset(SELLERSPRITE_TOOL_SEMANTICS)
SELLERSPRITE_V2_TOOLS = {
    "ads_insights_lookup": (_spec("asin_traffic", PROFILE_RECORDS, "asin"), "竞品广告洞察"),
    "asin_review_list": (_spec("asin_review", PROFILE_RECORDS, "review"), "商品评论样本"),
    "asin_review_list_extended": (_spec("asin_review", PROFILE_RECORDS, "review"), "扩展商品评论样本"),
    "asin_detail": (_spec("asin_detail", PROFILE_ENTITY, "asin"), "亚马逊商品详情"),
    "asin_list": (_spec("product_discovery", PROFILE_RECORDS, "asin"), "商品研究样本"),
    "asin_sales_trend": (_spec("asin_detail", PROFILE_TREND, "asin"), "亚马逊商品销量趋势"),
    "asin_related_list": (_spec("asin_traffic", PROFILE_RELATIONSHIP, "asin"), "关联商品列表"),
    "keepa_trend": (_spec("asin_detail", PROFILE_TREND, "asin"), "商品历史趋势"),
    "asin_coreKeyword_trend": (_spec("asin_traffic", PROFILE_TREND, "keyword"), "商品核心关键词趋势"),
    "asin_prediction_sales": (_spec("asin_detail", PROFILE_TREND, "asin"), "商品销量预测"),
    "asin_content_list": (_spec("asin_detail", PROFILE_RECORDS, "asin"), "商品详情页内容"),
    "bsr_prediction_sales": (_spec("asin_detail", PROFILE_TREND, "category"), "类目排名对应销量预测"),
    "category_trend": (_spec("market_validation", PROFILE_TREND, "category"), "类目历史趋势"),
    "category_top_list": (_spec("market_validation", PROFILE_RECORDS, "category"), "类目榜单"),
    "category_ai_feature_list": (_spec("market_validation", PROFILE_RECORDS, "category"), "类目人群与使用场景"),
    "category_search": (_spec("category_resolution", PROFILE_REFERENCE, "category"), "类目节点搜索"),
    "category_stats_list": (_spec("market_discovery", PROFILE_RECORDS, "category"), "类目市场统计"),
    "category_report_detail": (_spec("market_validation", PROFILE_ENTITY, "category"), "类目分析报告"),
    "category_demand_report": (_spec("market_validation", PROFILE_ENTITY, "category"), "类目需求报告"),
    "category_demand_trend": (_spec("market_validation", PROFILE_TREND, "category"), "类目需求趋势"),
    "keyword_asin_list": (_spec("asin_traffic", PROFILE_RECORDS, "keyword"), "商品流量关键词"),
    "keyword_related_list": (_spec("keyword_discovery", PROFILE_RECORDS, "keyword"), "相关关键词研究"),
    "keyword_conversion_analysis": (_spec("keyword_discovery", PROFILE_RECORDS, "keyword"), "关键词转化分析"),
    "keyword_trend": (_spec("trend_validation", PROFILE_TREND, "keyword"), "关键词历史趋势"),
    "keyword_google_trend": (_spec("trend_validation", PROFILE_TREND, "keyword"), "谷歌搜索趋势"),
    "keyword_batch_info": (_spec("keyword_discovery", PROFILE_RECORDS, "keyword"), "关键词批量指标"),
    "keyword_aba_list": (_spec("keyword_discovery", PROFILE_RECORDS, "keyword"), "亚马逊品牌分析关键词榜"),
    "keyword_aba_trend": (_spec("trend_validation", PROFILE_TREND, "keyword"), "亚马逊品牌分析关键词趋势"),
}
SELLERSPRITE_TOOL_SEMANTICS.update({name: spec for name, (spec, _) in SELLERSPRITE_V2_TOOLS.items()})
SELLERSPRITE_TOOL_TITLES.update({name: title for name, (_, title) in SELLERSPRITE_V2_TOOLS.items()})
SELLERSPRITE_TOOL_CAPABILITIES = {
    name: semantic.capability for name, semantic in SELLERSPRITE_TOOL_SEMANTICS.items()
}

SELLERSPRITE_V2_FIELD_LABELS = {
    "metrics": "返回指标", "metric": "指标名称", "series": "指标序列", "ts": "时间戳（UTC 秒）",
    "value": "指标值", "snapshot": "商品快照", "parent_change_his": "父体变更历史",
    "parent_asin": "父体商品编号", "data_asin": "数据归属商品编号",
    "parent_sales": "父体月销量", "child_sales": "子体月销量快照",
    "parent_sales_amount": "父体月销售额", "child_sales_amount": "子体月销售额",
    "recent_daily_sales": "近期逐日估算", "daily_sales": "日销量估算", "daily_sales5_ma": "五日移动平均销量",
    "buybox": "购物车价格", "buy_box": "购物车价格", "deal_price": "促销价", "price_list": "标价",
    "price_fba": "亚马逊配送价格", "price_fbm": "卖家配送价格", "price_prime": "会员价格",
    "buy_box_seller_id_history": "购物车卖家历史", "sub_sales_rank": "子类目销量排名",
    "monthly_sold_history": "子体近一个月销量快照", "coupon_history": "优惠券历史",
    "one_time_coupon_history": "一次性优惠券历史", "sellers": "卖家数量",
    "daily": "逐日历史估算", "days": "天数", "predicted_sales": "历史估算销量",
    "date_range": "日期范围", "start_date": "起始日期", "end_date": "结束日期",
    "period_start": "统计期开始", "period_end": "统计期结束", "date_label": "周期标签",
    "avg_daily_sales": "日均历史估算销量", "total_predicted_sales": "区间历史估算销量",
    "est_daily_sales": "按排名估算日销量", "est_mon_sales": "按排名估算月销量",
    "campaigns": "广告活动", "groups": "广告组", "campaign_id": "广告活动编号", "ad_id": "广告组编号",
    "history": "历史记录", "keywords_count": "关键词数量", "begin_date": "开始日期",
    "interval": "统计粒度", "first_effective_date": "最早有效日期", "last_effective_date": "最近有效日期",
    "ad_count": "广告组数量", "campaign_count": "广告活动数量", "type": "类型",
    "buckets": "分布区间", "key": "分组键", "label": "分组名称", "months": "统计月份",
    "revenue": "销售额", "product_share": "商品数量占比", "asin_share": "商品编号占比",
    "sales_share": "销量占比", "revenue_share": "销售额占比", "data_month": "数据月份",
    "total_revenue": "总销售额", "total_sales": "总销量", "avg_bsr": "平均销量排名",
    "avg_price": "平均售价", "avg_sales": "平均销量", "avg_revenue": "平均销售额",
    "avg_reviews": "平均评论数", "avg_sellers": "平均卖家数", "products": "商品数量或列表",
    "brand_concentration": "品牌集中度", "product_concentration": "商品集中度",
    "seller_concentration": "卖家集中度", "product_count": "商品总数", "sample_products": "样本商品数",
    "seller_nation_ratios": "卖家来源分布", "nation": "国家或地区", "ratio": "占比",
}
SELLERSPRITE_RENDER_SPECS = {
    name: ToolRenderSpec(
        name,
        semantic.profile,
        semantic.entity_type,
        evidence_title=SELLERSPRITE_TOOL_TITLES[name],
        contract_source="sellersprite_api",
        field_labels=SELLERSPRITE_V2_FIELD_LABELS if name in SELLERSPRITE_V2_TOOLS else {},
    )
    for name, semantic in SELLERSPRITE_TOOL_SEMANTICS.items()
}
SELLERSPRITE_CURRENT_TOOL_NAMES = frozenset(SELLERSPRITE_TOOL_SEMANTICS)

_INTERNAL_CALL_RE = re.compile(r"\bcall:\d+\b")
_INTERNAL_TOOL_RE = re.compile(r"\bsellersprite__([A-Za-z0-9_]+)\b")


def _report_context_value(value: Any) -> Any:
    """Remove audit provenance from shared dossier metadata before report input."""
    if isinstance(value, Mapping):
        return {
            str(key): _report_context_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_report_context_value(item) for item in value]
    if isinstance(value, tuple):
        return [_report_context_value(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace_tool(match: re.Match[str]) -> str:
        tool_name = match.group(1)
        return SELLERSPRITE_TOOL_TITLES.get(tool_name, "内部数据源")

    text = _INTERNAL_CALL_RE.sub("本次证据", value)
    text = _INTERNAL_TOOL_RE.sub(replace_tool, text)
    text = text.replace("source_ref", "对应证据段").replace("arguments", "查询范围")
    for raw, label in {
        "Amazon": "亚马逊",

        "ASIN": "亚马逊商品编号",
        "FastMoss": "短视频电商数据平台",
        "SellerSprite": "亚马逊数据平台",
    }.items():
        text = re.sub(rf"\b{re.escape(raw)}\b", label, text)
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    return text


def sellersprite_business_payload(value: Any) -> Any:
    """Remove only the documented response envelope, preserving its business payload."""
    if isinstance(value, Mapping) and "data" in value and any(
        key in value for key in ("code", "message", "msg", "success", "status")
    ):
        return value.get("data")
    if isinstance(value, Mapping) and isinstance(value.get("billing"), Mapping):
        return {key: item for key, item in value.items() if key not in {"billing", "requestId"}}
    return value


def sellersprite_v2_coverage(tool_name: str, data: Any) -> dict[str, int] | None:
    """Count the returned business records for V2 tools with a defined evidence shape."""
    if not isinstance(data, Mapping):
        return None
    series = data.get("series")
    if tool_name == "asin_sales_trend" and isinstance(series, Mapping):
        return {
            str(metric): sum(isinstance(row, Mapping) and bool(row.get("date"))
                             and row.get("value") is not None for row in rows)
            for metric, rows in series.items() if isinstance(rows, list)
        }
    if tool_name == "keepa_trend" and isinstance(series, Mapping):
        axis = data.get("ts")
        return {
            str(metric): sum(
                isinstance(stamp, (int, float)) and 0 <= stamp <= 4102444800 and point not in (None, "")
                for stamp, point in zip(axis, values)
            )
            if isinstance(axis, list) and len(axis) == len(values) else 0
            for metric, values in series.items() if isinstance(values, list)
        }
    if tool_name == "asin_prediction_sales" and isinstance(data.get("daily"), list):
        return {"daily": sum(isinstance(row, Mapping) and bool(row.get("date"))
                             and row.get("predictedSales") is not None for row in data["daily"])}
    if tool_name == "ads_insights_lookup" and any(isinstance(data.get(key), list) for key in ("campaigns", "groups")):
        return {
            key: sum(isinstance(row, Mapping) and bool(row.get(id_key)) for row in data[key])
            if isinstance(data.get(key), list) else 0
            for key, id_key in (("campaigns", "campaignId"), ("groups", "adId"))
        }
    if tool_name == "category_trend" and isinstance(data.get("metrics"), list):
        return {
            str(row["metric"]): sum(isinstance(bucket, Mapping) and bool(bucket) for bucket in row["buckets"])
            if isinstance(row.get("buckets"), list) else 0
            for row in data["metrics"] if isinstance(row, Mapping) and row.get("metric")
        }
    return None


def _v2_evidence_notes(tool_name: str, data: Any, coverage: dict[str, int] | None) -> list[str]:
    if coverage is None:
        return []
    notes = ["实际数据覆盖（可用记录数）"]
    notes.extend(f"- {metric}：{count} 条" for metric, count in coverage.items())
    if not coverage:
        notes.append("- 本次没有可用记录。")
    if tool_name == "asin_sales_trend":
        notes.append("月度价格、排名、评分和评论数为月末有效值。子体销量为规格快照，父体销量按父体 ASIN 单独判定。")
    if tool_name == "keepa_trend":
        axis = data.get("ts")
        if isinstance(axis, list) and axis and all(isinstance(value, (int, float)) and 0 <= value <= 4102444800 for value in axis):
            first = datetime.fromtimestamp(min(axis), timezone.utc).date().isoformat()
            last = datetime.fromtimestamp(max(axis), timezone.utc).date().isoformat()
            notes.append(f"时间轴包含 {len(axis)} 个点，UTC 日期范围 {first} 至 {last}。与时间轴等长的序列按行对应。空值仅表示本次没有返回观测值，无法据此确定缺失原因。")
    if tool_name == "asin_prediction_sales":
        notes.append("逐日销量为历史估算，时间止于最近有估算的日期。")
    if tool_name == "ads_insights_lookup":
        notes.append("活动和广告组的记录数仅代表本次返回页。按各行 ASIN 和活动编号核对归属，只有变体关系已验证时才能把其他 ASIN 归到同一父体。")
        groups = data.get("groups")
        if isinstance(groups, list):
            counts = Counter(
                str(row["asin"]) if re.fullmatch(r"[A-Z0-9]{10}", str(row.get("asin") or "")) else "归属未提供"
                for row in groups if isinstance(row, Mapping) and row.get("adId")
            )
            if counts:
                notes.append("广告组按 ASIN 的程序统计（直接引用这些条数）：" + "，".join(
                    f"{asin} {count} 条" for asin, count in counts.most_common()
                ) + "。")
    if tool_name == "category_trend":
        notes.append("区间数为当前统计期和类目样本中返回的分桶数量。类目集中度另取类目分析报告。")
    return notes


def sellersprite_semantic_registry_diagnostics(
    runtime_tools: Iterable[Mapping[str, Any]], *, v2: bool | None = None,
) -> dict[str, Any]:
    runtime_names = {
        str(tool.get("name") or "") for tool in runtime_tools if tool.get("name")
    }
    registered = (
        set(SELLERSPRITE_TOOL_SEMANTICS) if v2 is None
        else set(SELLERSPRITE_V2_TOOLS if v2 else SELLERSPRITE_V1_TOOL_NAMES)
    )
    return {
        "registered": len(registered),
        "runtime": len(runtime_names),
        "missing_semantics": sorted(runtime_names - registered),
        "missing_runtime": sorted(registered - runtime_names),
    }


def _business_data(evidence: Mapping[str, Any]) -> Any:
    if "data" in evidence:
        return sellersprite_business_payload(evidence.get("data"))
    for key in ("products", "items", "results"):
        if key in evidence:
            return {key: evidence.get(key)}
    return None


def render_sellersprite_current_evidence(evidence: Mapping[str, Any]) -> RenderedToolEvidence:
    """Render one current-turn SellerSprite result without dropping fields."""
    full_tool_name = str(evidence.get("tool") or "sellersprite__unknown")
    entry = {
        "source_ref": "current-call",
        "tool_name": full_tool_name,
        "arguments": evidence.get("arguments") if isinstance(evidence.get("arguments"), dict) else {},
        "business_data": _business_data(evidence),
        "evidence_fence": {
            "data_state": evidence.get("data_state"),
            "ok": evidence.get("ok"),
            "enough_data": evidence.get("enough_data"),
        },
        "error": evidence.get("error"),
    }
    return render_sellersprite_tool_evidence(entry)


def render_sellersprite_tool_evidence(entry: Mapping[str, Any]) -> RenderedToolEvidence:
    """Render one normalized SellerSprite report-evidence entry."""
    full_tool_name = str(entry.get("tool_name") or "sellersprite__unknown")
    tool_name = full_tool_name.split("__", 1)[-1]
    if tool_name not in SELLERSPRITE_RENDER_SPECS:
        data = entry.get("business_data")
        paths = business_leaf_paths(data)
        reason = "运行时工具没有登记语义字段契约"
        return RenderedToolEvidence(
            markdown=(
                "## 未登记的业务证据\n\n"
                "该段返回仅保留在审计证据中，未交给报告模型推理；系统已记录缺失契约诊断。"
            ),
            tool_name=tool_name,
            profile=PROFILE_GENERIC,
            node_types=["ContractIsolation"],
            business_leaf_paths=paths,
            excluded_paths=paths,
            exclusion_reasons={path: reason for path in paths},
            diagnostics=[f"{tool_name}: {reason}"],
            fallback=True,
        )
    data = entry.get("business_data")
    coverage = sellersprite_v2_coverage(tool_name, data)
    fence = entry.get("evidence_fence") or {}
    if coverage is not None and not any(coverage.values()) and fence.get("data_state") != "error" and not entry.get("error"):
        entry = {**entry, "evidence_fence": {**fence, "data_state": "empty"}}
    renderer = SemanticToolRenderer(
        entry,
        render_specs=SELLERSPRITE_RENDER_SPECS,
        strict_contract=True,
    )
    try:
        result = renderer.render()
    except Exception as exc:
        data = entry.get("business_data")
        paths = business_leaf_paths(data)
        spec = SELLERSPRITE_RENDER_SPECS[tool_name]
        reason = f"语义字段契约渲染失败：{type(exc).__name__}"
        return RenderedToolEvidence(
            markdown=(
                f"## {spec.evidence_title}\n\n"
                "该段业务返回未通过已登记的语义字段契约，因此仅保留在审计证据中，"
                "未交给报告模型推理。"
            ),
            tool_name=tool_name,
            profile=spec.profile,
            node_types=["ContractIsolation"],
            business_leaf_paths=paths,
            excluded_paths=paths,
            exclusion_reasons={path: reason for path in paths},
            diagnostics=[f"{tool_name}: {type(exc).__name__}: {exc}"],
            fallback=True,
        )
    notes = _v2_evidence_notes(tool_name, data, coverage)
    if tool_name in SELLERSPRITE_V2_TOOLS:
        error = entry.get("error")
        if not error and isinstance(data, Mapping) and isinstance(data.get("error"), Mapping):
            error = data["error"].get("message")
        if error:
            notes.append("接口反馈：" + re.sub(r"\s+", " ", str(error)).strip()[:350])
    if notes:
        title, _, body = result.markdown.partition("\n")
        result.markdown = "\n\n".join((title, "\n".join(notes), body.lstrip("\n")))
    return result


def render_sellersprite_evidence_document(
    dossier: Mapping[str, Any],
) -> RenderedEvidenceDocument:
    """Render a complete SellerSprite dossier while isolating per-call failures."""
    lines = ["# 亚马逊调研证据"]
    context = {
        "report_date": dossier.get("report_date"),
        "research_task": dossier.get("research_task") or {},
        "quality_summary": dossier.get("quality_summary") or {},
    }
    lines.extend([
        "",
        json_to_markdown(
            localize_semantic_value(_report_context_value(context)),
            title="调研上下文",
            include_paths=False,
        ).rstrip(),
    ])
    results: list[RenderedToolEvidence] = []
    for entry in dossier.get("tool_evidence") or []:
        if not isinstance(entry, Mapping):
            continue
        result = render_sellersprite_tool_evidence(entry)
        results.append(result)
        lines.extend(["", result.markdown])
    boundaries = dossier.get("hard_fact_boundaries")
    if boundaries:
        lines.extend([
            "",
            json_to_markdown(
                localize_semantic_value(_report_context_value(boundaries)),
                title="硬事实边界",
                include_paths=False,
            ).rstrip(),
        ])
    return RenderedEvidenceDocument(
        markdown="\n".join(lines).rstrip() + "\n",
        tool_results=results,
    )


__all__ = [
    "SELLERSPRITE_CURRENT_TOOL_NAMES",
    "SELLERSPRITE_RENDER_SPECS",
    "SELLERSPRITE_TOOL_CAPABILITIES",
    "SELLERSPRITE_TOOL_SEMANTICS",
    "SELLERSPRITE_TOOL_TITLES",
    "SellerSpriteToolSemantic",
    "render_sellersprite_current_evidence",
    "render_sellersprite_tool_evidence",
    "render_sellersprite_evidence_document",
    "sellersprite_business_payload",
    "sellersprite_semantic_registry_diagnostics",
]
