"""Synthetic requests and public test fixtures, never conversations from storage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from astrbot.core.agent.tool import FunctionTool, ToolSet


@dataclass
class Work:
    name: str
    prompt: str | None
    system: str = "请用清晰、准确的中文回答，注意保留题目给定的约束。"
    contexts: list | None = None
    tools: Any = None
    choice: str = "auto"
    consumer: Any = None


def tool(name, description, key):
    schema = {
        "type": "object",
        "properties": {key: {"type": "string"}},
        "required": [key],
        "additionalProperties": False,
    }
    return ToolSet(
        tools=[FunctionTool(name=name, description=description, parameters=schema)]
    )


def short(variant):
    return [
        "毛衣平放晾干和挂起来晾干有什么区别？两句话回答。",
        "为什么刚从冰箱拿出来的易拉罐外壁会出现小水珠？请用两句话解释。",
        "为什么同一杯水倒在宽盘子里干得更快？用一句话解释。",
        "早上出门前发现鞋带总松，怎么打结更牢？两句话说明。",
    ][variant % 4]


def work(case, variant):
    if case == 1:
        return [Work("chat", short(variant))]
    if case == 2:
        return [
            Work(
                "essay",
                [
                    "为社区花园新成员写一篇约六百字的实践指南，讲如何在小阳台安排全年种植。请涵盖光照、浇水、土壤、轮作和失败后的补救，给出连贯的例子。",
                    "为第一次组织旧物交换集市的志愿者写一篇约六百字的实用指南，依次讲筹备、场地标识、分类、当日协调和剩余物品安排，举具体例子。",
                ][variant % 2],
            )
        ]
    if case == 3:
        data = "\n".join(
            f"R{i:03d} | {['青', '绿', '红', '蓝'][i % 4]}组 | {17 * i % 137 + 2} 件 | 第 {i % 13 + 1} 架"
            for i in range(1, 321)
        )
        history = [
            {
                "role": "user",
                "content": "这是本次盘点的内部编号、分组、数量与货架。请先记住以便查询。\n"
                + data,
            },
            {"role": "assistant", "content": "已收到这份盘点表。"},
            {"role": "user", "content": "数量单位是什么？"},
            {"role": "assistant", "content": "件。"},
        ]
        return [
            Work(
                "lookup",
                f"只给出 R{118 + variant:03d} 的分组、数量与货架。",
                contexts=history,
            )
        ]
    if case == 4:
        return [
            Work(
                "lookup",
                f"请调用查询工具获取订单 A{517 + variant} 的配送状态。",
                tools=tool("lookup_order", "按订单号查询配送状态。", "order_id"),
                choice="required",
            )
        ]
    if case == 6:
        return [
            Work(
                "leg1",
                f"请用工具查询编号 C{33 + variant}。如果返回 next，请用它作为新编号继续查，直到收到结果。最后只告诉我结果。",
                tools=tool(
                    "query_record",
                    "查询指定编号，输入只能来自用户或上一个结果的 next，一次只查一个。",
                    "code",
                ),
            )
        ]
    if case == 12:
        return [Work("left", short(variant)), Work("right", short(variant + 2))]
    if case == 13:
        topic = (
            "社区图书馆年度阅读节，涵盖老年人、儿童、通勤者与亲子家庭",
            "自然博物馆公众开放周，涵盖植物、地质、生态与天文展区",
        )[variant % 2]
        return [
            Work(
                "long",
                f"为第一次参与{topic}的志愿者编写一份可直接使用的中文手册。"
                "请用十二章，依次说明目标、分工、场地、标识、访客动线、展台准备、"
                "活动带领、无障碍支持、讲解范例、临时调整、收场和复盘。"
                "每章约三百五十字，写出具体做法和一个不同的现场例子，全文约四千二百字。"
                "直接写出完整手册，不要只列提纲。",
            )
        ]
    raise ValueError("Unknown benchmark case")


def continuation(case, first, response, step, variant):
    """Share one real, unmodified F history across all protocol arms in a block."""
    if case not in (3, 6) or response is None:
        return None
    history = list(first.contexts or [])
    if first.prompt is not None:
        history.append({"role": "user", "content": first.prompt})
    parts = []
    if response.reasoning_signature:
        parts.append(
            {
                "type": "think",
                "encrypted": response.reasoning_signature,
                "replay_origin": response.replay_origin,
                "think": "",
            }
        )
    if response.completion_text:
        parts.append({"type": "text", "text": response.completion_text})
    assistant = {"role": "assistant", "content": parts}
    history.append(assistant)
    if case == 3:
        if step > 1:
            return None
        return Work(
            "followup", f"R{245 + variant:03d} 呢？按刚才的格式列出。", contexts=history
        )
    if (
        step > 2
        or len(response.tools_call_name) != 1
        or response.tools_call_name[0] != "query_record"
    ):
        return None
    call = response.tools_call_ids[0]
    import json

    assistant["tool_calls"] = [
        {
            "id": call,
            "type": "function",
            "function": {
                "name": "query_record",
                "arguments": json.dumps(
                    response.tools_call_args[0],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            },
        }
    ]
    result = '{"next":"Z9"}' if step == 1 else '{"result":"北侧二楼，周六开放"}'
    history.append({"role": "tool", "tool_call_id": call, "content": result})
    return Work("leg" + str(step + 1), None, contexts=history, tools=first.tools)
