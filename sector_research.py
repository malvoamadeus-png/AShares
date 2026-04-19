# -*- coding: utf-8 -*-
"""板块调研流水线：直接读取 Supabase 板块数据并写回 Supabase。"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ark_client import ArkSectorResearchClient, MODEL_NAME as DOUBAO_MODEL_NAME
from gemini_client import GeminiSectorResearchClient, MODEL_NAME as GEMINI_MODEL_NAME
from openai_client import OpenAISectorResearchClient, MODEL_NAME as GPT_MODEL_NAME
from shared.sector_storage import (
    fetch_existing_sector_research,
    fetch_sector_rows,
    fetch_sector_stocks_for_date,
    get_latest_sector_trade_date,
    insert_sector_research_meta,
    upsert_sector_research_result,
)


DEFAULT_DB_PATH = Path(__file__).resolve().parent / "sector_ranking.db"
DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent / "DeepResearchPrompt.txt"
RESEARCH_KEYS = [
    "classification_check",
    "today_reason",
    "historical_cases",
    "sustainability_judgement",
    "future_triggers",
    "upstream_downstream_rotation",
]
CLASSIFICATION_ONLY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "classification_label": {
            "type": "string",
            "enum": ["accurate", "suspicious"],
        },
        "classification_check": {"type": "string"},
        "possible_true_driver": {"type": "string"},
    },
    "required": ["classification_label", "classification_check"],
    "additionalProperties": False,
}


@dataclass
class SectorInfo:
    rank: int
    code: str
    name: str
    change_pct: float | None


SKIPPED_NON_CONCEPT_SECTOR_CODES = {
    "BK1645",
    "BK1630",
    "BK1050",
    "BK0815",
    "BK1637",
    "BK0816",
    "BK1051",
}
SKIPPED_NON_CONCEPT_SECTOR_NAMES = {
    "昨日打二板以上表现",
    "昨日首板",
    "昨日涨停_含一字",
    "昨日涨停",
    "东方财富热股",
    "昨日连板",
    "昨日连板_含一字",
}


def _parse_trade_date(raw: str | None) -> date:
    if not raw:
        latest_trade_date = get_latest_sector_trade_date()
        return latest_trade_date or date.today()
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _normalize_sector_name(name: str) -> str:
    return "".join((name or "").split())


def _should_skip_non_concept_sector(sector: SectorInfo) -> bool:
    code = (sector.code or "").strip().upper()
    name = _normalize_sector_name(sector.name)
    return code in SKIPPED_NON_CONCEPT_SECTOR_CODES or name in SKIPPED_NON_CONCEPT_SECTOR_NAMES


def _validate_result(obj: dict[str, Any]) -> dict[str, str]:
    for key in RESEARCH_KEYS:
        if key not in obj:
            raise ValueError(f"结构化结果缺少字段 {key}")
        if not isinstance(obj[key], str):
            obj[key] = str(obj[key])
    return {k: obj[k] for k in RESEARCH_KEYS}


def _is_classification_suspicious(text: str) -> bool:
    s = (text or "").strip().lower()
    if not s:
        return False
    keywords = [
        "分类存疑",
        "存疑",
        "误判",
        "false",
        "不准确",
        "错配",
        "分类错误",
        "可能有误",
    ]
    return any(k in s for k in keywords)


def _normalize_classification_label(label_text: str, check_text: str) -> str:
    s = (label_text or "").strip().lower()
    if s in {"accurate", "suspicious"}:
        return s
    if "accurate" in s:
        return "accurate"
    if "suspicious" in s:
        return "suspicious"
    return "suspicious" if _is_classification_suspicious(check_text) else "accurate"


def _read_prompt_template(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    if text.count("{}") < 3:
        raise ValueError("Prompt 模板需要至少 3 个 `{}` 占位符（板块名、个股列表、当日其他领涨板块）")
    return text


def _build_stock_map(trade_date: date) -> dict[str, list[tuple[str, float | None]]]:
    rows = fetch_sector_stocks_for_date(trade_date)
    stock_map: dict[str, list[tuple[str, float | None]]] = {}
    for row in rows:
        sector_code = str(row.get("sector_code") or "").strip()
        stock_name = str(row.get("stock_name") or "").strip()
        if not sector_code or not stock_name:
            continue
        raw_f3 = row.get("stock_change_f3")
        change_pct = float(raw_f3) if raw_f3 is not None else None
        stock_map.setdefault(sector_code, []).append((stock_name, change_pct))
    return stock_map


def _stock_text(stock_map: dict[str, list[tuple[str, float | None]]], sector_code: str) -> str:
    rows = stock_map.get(sector_code, [])
    if not rows:
        return "暂无板块成分股数据"

    parts: list[str] = []
    for stock_name, f3 in rows:
        if f3 is None:
            parts.append(f"{stock_name}(f3=NA)")
        else:
            parts.append(f"{stock_name}(f3={f3})")
    return "，".join(parts)


def _other_sectors_text(all_sectors: list[SectorInfo], current_sector_code: str) -> str:
    parts: list[str] = []
    for sector in all_sectors:
        if sector.code == current_sector_code:
            continue
        if sector.change_pct is None:
            parts.append(f"{sector.name}(涨幅=NA)")
        else:
            parts.append(f"{sector.name}(涨幅={(sector.change_pct * 100):.2f}%)")
    return "，".join(parts) if parts else "无"


def _build_prompt(template: str, sector_name: str, stocks_text: str, other_sectors_text: str) -> str:
    try:
        base = template.format(sector_name, stocks_text, other_sectors_text)
    except Exception as exc:
        raise ValueError("Prompt 模板格式错误，预期包含三个 `{}` 占位符") from exc
    format_guard = """

请严格输出 JSON（不要输出代码块），并确保 6 个字段均为字符串。
字段内容请用 Markdown 小节和列表增强可读性，至少满足：
- classification_check：必须给出“分类准确”或“分类存疑”，并附带证据与更可能主驱动概念
- today_reason：必须包含“关键事实”“逻辑推演”“市场认可路径”
- today_reason 中每条关键事实必须标注来源日期（如 [2026-03-04]）
- today_reason 中必须明确“增量事件”或“存量逻辑反复交易”
- historical_cases：至少 2 个历史案例（时间、触发、走势、回调、相似度）
- sustainability_judgement：必须包含“驱动力属性定性”“底层逻辑寿命分析”“证伪信号”
- future_triggers：给出时间线、正负触发、潜在影响
- upstream_downstream_rotation：列出上下游传导链条、强弱与时序
若 classification_check 为“分类存疑”，其余 5 个字段可聚焦更可能的主驱动概念做简化分析，但字段不可缺失。
请优先引用高可信来源，并明确区分“事实”与“推理”。
""".strip()
    return f"{base}\n\n{format_guard}"


def _build_classification_prompt(sector_name: str, stocks_text: str, other_sectors_text: str) -> str:
    return f"""
今日A股【{sector_name}】板块大幅上涨，领涨股包括：{stocks_text}。当日其他领涨板块包括：{other_sectors_text}。

请你只做“分类准确性判断”，不要输出其他分析维度。
你必须判断该板块上涨是否由本板块主逻辑驱动，还是被其他更强概念带动（分类错配）。

输出要求：
- 仅输出 JSON（不要输出代码块）
- 输出字段固定为：
  - classification_label: 只能是 accurate 或 suspicious
  - classification_check: 对结论的证据说明
  - possible_true_driver: 若 suspicious，填写更可能主驱动概念；若 accurate，可留空字符串
""".strip()


def _load_sectors(
    trade_date: date,
    skip_existing: bool = False,
    completed_model_name: str | None = None,
) -> list[SectorInfo]:
    existing = fetch_existing_sector_research(trade_date) if skip_existing else {}
    sectors: list[SectorInfo] = []
    for row in fetch_sector_rows(trade_date):
        sector = SectorInfo(
            rank=int(row.get("rank") or 0),
            code=str(row.get("code") or "").strip(),
            name=str(row.get("name") or "").strip(),
            change_pct=float(row["change_pct"]) if row.get("change_pct") is not None else None,
        )
        if not sector.code or not sector.name:
            continue
        if skip_existing:
            existing_row = existing.get(sector.code)
            if existing_row and str(existing_row.get("model_name") or "").strip() == (completed_model_name or ""):
                continue
        sectors.append(sector)
    return sectors


def _save_research_result(
    trade_date: date,
    sector: SectorInfo,
    result: dict[str, str],
    model_name: str,
    raw_json: str,
) -> None:
    upsert_sector_research_result(
        trade_date=trade_date,
        sector_code=sector.code,
        sector_name=sector.name,
        result=result,
        model_name=model_name,
        raw_json=raw_json,
    )


def _save_meta(
    trade_date: date,
    sector_code: str,
    request_id: str | None,
    latency_ms: int | None,
    input_tokens: int | None,
    output_tokens: int | None,
    status: str,
    error_message: str | None,
) -> None:
    insert_sector_research_meta(
        trade_date=trade_date,
        sector_code=sector_code,
        request_id=request_id,
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        status=status,
        error_message=error_message,
    )


def run_research(
    trade_date: date | None = None,
    limit: int | None = None,
    db_path: Path | None = None,
    prompt_path: Path | None = None,
    dry_run: bool = False,
    skip_existing: bool = False,
    model: str = "gpt",
    gemini_thinking_level: str = "high",
    gemini_include_thoughts: bool = False,
    strict_classification: bool = False,
) -> dict[str, int]:
    _ = db_path
    target_trade_date = trade_date or get_latest_sector_trade_date() or date.today()
    prompt_path = prompt_path or DEFAULT_PROMPT_PATH
    template = _read_prompt_template(prompt_path)

    if model == "gemini":
        model_name = GEMINI_MODEL_NAME
    elif model == "gpt":
        model_name = GPT_MODEL_NAME
    else:
        model_name = DOUBAO_MODEL_NAME

    loaded_sectors = _load_sectors(
        target_trade_date,
        skip_existing=skip_existing,
        completed_model_name=model_name,
    )
    if not loaded_sectors:
        if skip_existing:
            return {"total": 0, "success": 0, "failed": 0}
        raise RuntimeError(f"未找到 {target_trade_date.isoformat()} 的板块数据，请先运行 sector_ranking.py")

    sectors: list[SectorInfo] = []
    for sector in loaded_sectors:
        if _should_skip_non_concept_sector(sector):
            print(f"[skip] 非概念板块，跳过五要素调研: {sector.name} ({sector.code})")
            continue
        sectors.append(sector)

    if limit and limit > 0:
        sectors = sectors[:limit]
    if not sectors:
        print("[info] 过滤后无可调研的概念板块")
        return {"total": 0, "success": 0, "failed": 0}

    stock_map = _build_stock_map(target_trade_date)

    if dry_run:
        client = None
    elif model == "gemini":
        client = GeminiSectorResearchClient(
            model=GEMINI_MODEL_NAME,
            thinking_level=gemini_thinking_level,
            include_thoughts=gemini_include_thoughts,
        )
    elif model == "gpt":
        client = OpenAISectorResearchClient(model=GPT_MODEL_NAME)
    else:
        client = ArkSectorResearchClient(model=DOUBAO_MODEL_NAME)

    success = 0
    failed = 0

    print(f"[info] 交易日: {target_trade_date.isoformat()}, 模型: {model_name}, 板块数: {len(sectors)}")

    if strict_classification and model != "gemini" and not dry_run:
        raise ValueError("--strict-classification 目前仅支持 --model gemini")

    if strict_classification and not dry_run and model == "gemini":
        stage1: list[
            tuple[SectorInfo, str, str, str, str, str | None, dict[str, int], str]
        ] = []
        for i, sector in enumerate(sectors, 1):
            print(f"[stage1] ({i}/{len(sectors)}) 分类判定: {sector.name} ...")
            stocks_text = _stock_text(stock_map, sector.code)
            other_sectors_text = _other_sectors_text(sectors, sector.code)
            cls_prompt = _build_classification_prompt(
                sector_name=sector.name,
                stocks_text=stocks_text,
                other_sectors_text=other_sectors_text,
            )
            assert client is not None
            cls_result = client.run_research(
                cls_prompt,
                schema=CLASSIFICATION_ONLY_SCHEMA,
            )
            classification_check = str(cls_result.parsed.get("classification_check", ""))
            label = _normalize_classification_label(
                str(cls_result.parsed.get("classification_label", "")),
                classification_check,
            )
            stage1.append(
                (
                    sector,
                    stocks_text,
                    other_sectors_text,
                    label,
                    classification_check,
                    cls_result.request_id,
                    cls_result.usage,
                    cls_result.raw_text,
                )
            )

        for idx, (
            sector,
            stocks_text,
            other_sectors_text,
            label,
            classification_check,
            cls_request_id,
            cls_usage,
            cls_raw_text,
        ) in enumerate(stage1, 1):
            print(f"[stage2] ({idx}/{len(stage1)}) {sector.name} [分类={label}] ...")
            start = time.perf_counter()
            request_id: str | None = cls_request_id
            usage: dict[str, int] = dict(cls_usage)
            try:
                if label == "suspicious":
                    print(f"[skip] ({idx}/{len(stage1)}) {sector.name} 分类存疑，跳过五要素分析")
                    parsed = {
                        "classification_check": classification_check,
                        "today_reason": "",
                        "historical_cases": "",
                        "sustainability_judgement": "",
                        "future_triggers": "",
                        "upstream_downstream_rotation": "",
                    }
                    _save_research_result(
                        trade_date=target_trade_date,
                        sector=sector,
                        result=parsed,
                        model_name=model_name,
                        raw_json=cls_raw_text,
                    )
                    latency_ms = int((time.perf_counter() - start) * 1000)
                    _save_meta(
                        trade_date=target_trade_date,
                        sector_code=sector.code,
                        request_id=request_id,
                        latency_ms=latency_ms,
                        input_tokens=usage.get("input_tokens", 0),
                        output_tokens=usage.get("output_tokens", 0),
                        status="skipped_classification_suspicious",
                        error_message=None,
                    )
                    success += 1
                    continue

                prompt = _build_prompt(template, sector.name, stocks_text, other_sectors_text)
                assert client is not None
                full_result = client.run_research(prompt)
                parsed = _validate_result(full_result.parsed)
                parsed["classification_check"] = classification_check
                request_id = ",".join([x for x in [cls_request_id, full_result.request_id] if x]) or None
                usage = {
                    "input_tokens": usage.get("input_tokens", 0) + full_result.usage.get("input_tokens", 0),
                    "output_tokens": usage.get("output_tokens", 0) + full_result.usage.get("output_tokens", 0),
                }
                _save_research_result(
                    trade_date=target_trade_date,
                    sector=sector,
                    result=parsed,
                    model_name=model_name,
                    raw_json=full_result.raw_text,
                )
                latency_ms = int((time.perf_counter() - start) * 1000)
                _save_meta(
                    trade_date=target_trade_date,
                    sector_code=sector.code,
                    request_id=request_id,
                    latency_ms=latency_ms,
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    status="success",
                    error_message=None,
                )
                success += 1
            except Exception as exc:
                latency_ms = int((time.perf_counter() - start) * 1000)
                _save_meta(
                    trade_date=target_trade_date,
                    sector_code=sector.code,
                    request_id=request_id,
                    latency_ms=latency_ms,
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    status="failed",
                    error_message=str(exc)[:1000],
                )
                print(f"[error] ({idx}/{len(stage1)}) {sector.name}: {type(exc).__name__}: {str(exc)[:220]}")
                failed += 1
    else:
        for i, sector in enumerate(sectors, 1):
            stocks_text = _stock_text(stock_map, sector.code)
            other_sectors_text = _other_sectors_text(sectors, sector.code)
            prompt = _build_prompt(template, sector.name, stocks_text, other_sectors_text)
            if dry_run:
                print(f"[dry-run] ({i}/{len(sectors)}) {sector.name}")
                _save_meta(
                    trade_date=target_trade_date,
                    sector_code=sector.code,
                    request_id=None,
                    latency_ms=0,
                    input_tokens=0,
                    output_tokens=0,
                    status="dry_run",
                    error_message=None,
                )
                success += 1
                continue

            start = time.perf_counter()
            print(f"[research] ({i}/{len(sectors)}) 调研: {sector.name} ...")
            request_id: str | None = None
            usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
            try:
                assert client is not None
                result = client.run_research(prompt)
                request_id = result.request_id
                usage = result.usage
                parsed = _validate_result(result.parsed)
                _save_research_result(
                    trade_date=target_trade_date,
                    sector=sector,
                    result=parsed,
                    model_name=model_name,
                    raw_json=result.raw_text,
                )
                latency_ms = int((time.perf_counter() - start) * 1000)
                _save_meta(
                    trade_date=target_trade_date,
                    sector_code=sector.code,
                    request_id=request_id,
                    latency_ms=latency_ms,
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    status="success",
                    error_message=None,
                )
                success += 1
            except Exception as exc:
                latency_ms = int((time.perf_counter() - start) * 1000)
                _save_meta(
                    trade_date=target_trade_date,
                    sector_code=sector.code,
                    request_id=request_id,
                    latency_ms=latency_ms,
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    status="failed",
                    error_message=str(exc)[:1000],
                )
                print(f"[error] ({i}/{len(sectors)}) {sector.name}: {type(exc).__name__}: {str(exc)[:220]}")
                failed += 1

    return {"total": len(sectors), "success": success, "failed": failed}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="板块调研流水线")
    parser.add_argument("--date", dest="trade_date", default=None, help="交易日，格式 YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=None, help="仅处理前 N 个板块")
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="跳过当日已存在于 sector_research_daily 的板块",
    )
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help="兼容旧参数，正式链路已不再使用 SQLite",
    )
    parser.add_argument(
        "--prompt-path",
        default=str(DEFAULT_PROMPT_PATH),
        help="Prompt 模板路径（含三个 {} 占位符）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="不调用模型，仅验证读取、Prompt 拼装与入库流程",
    )
    parser.add_argument(
        "--model",
        choices=["gemini", "doubao", "gpt"],
        default="gpt",
        help="模型提供方：gpt(默认，Gemini搜索+GPT分析)、gemini(Gemini全套) 或 doubao",
    )
    parser.add_argument(
        "--gemini-thinking-level",
        choices=["low", "medium", "high"],
        default="high",
        help="Gemini 思考深度（仅 --model gemini 生效）",
    )
    parser.add_argument(
        "--gemini-include-thoughts",
        action="store_true",
        help="Gemini 返回 thought summary（仅 --model gemini 生效）",
    )
    parser.add_argument(
        "--strict-classification",
        action="store_true",
        help="若分类判断为存疑/错误，则直接跳过后续五要素分析，仅记录分类判断",
    )
    return parser


if __name__ == "__main__":
    args = _build_parser().parse_args()
    target_trade_date = _parse_trade_date(args.trade_date)
    stats = run_research(
        trade_date=target_trade_date,
        limit=args.limit,
        db_path=Path(args.db_path),
        prompt_path=Path(args.prompt_path),
        dry_run=args.dry_run,
        skip_existing=args.skip_existing,
        model=args.model,
        gemini_thinking_level=args.gemini_thinking_level,
        gemini_include_thoughts=args.gemini_include_thoughts,
        strict_classification=args.strict_classification,
    )
    print(f"调研完成：total={stats['total']}, success={stats['success']}, failed={stats['failed']}")
