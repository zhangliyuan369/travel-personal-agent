"""Read-only AgentScope bridge. Caller identity and access are bound server-side."""

import asyncio

from agentscope.message import SystemMsg, TextBlock, ToolCallBlock, ToolResultState, UserMsg
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import ToolBase, ToolChoice, ToolChunk, Toolkit, ToolResponse
from openai import APITimeoutError
from pydantic import ValidationError

from .budget import Budget
from .extraction import UnsupportedInput, check_budget_source
from .maps import PlaceQuery, RouteQuery
from .registry import Registry, Skill, SkillFailure
from .runtime_policy import ExecutionBudget
from .usage import record_usage
from .weather import WeatherQuery


class SkillTool(ToolBase):
    is_read_only = True
    is_concurrency_safe = True

    def __init__(
        self, registry: Registry, skill: Skill, allowed: frozenset[str], budget: ExecutionBudget
    ):
        super().__init__()
        self.name = skill.name
        self.description = skill.description
        self.input_schema = skill.inputs.model_json_schema()
        self.registry = registry
        self.allowed = allowed
        self.budget = budget

    async def check_permissions(self, tool_input, context):
        behavior = (
            PermissionBehavior.ALLOW if self.name in self.allowed else PermissionBehavior.DENY
        )
        return PermissionDecision(behavior=behavior, message="服务端只读技能授权")

    async def call(self, **kwargs):
        try:
            output = await self.registry.invoke(self.name, kwargs, self.allowed, budget=self.budget)
        except SkillFailure as exc:
            return ToolChunk(
                content=[TextBlock(text=str(exc))],
                state=ToolResultState.ERROR,
                metadata={"code": exc.code, "status": exc.status},
            )
        return ToolChunk(
            content=[TextBlock(text=output.model_dump_json())],
            state=ToolResultState.SUCCESS,
            metadata={"result": output.model_dump(mode="json")},
        )


def as_toolkit(registry: Registry, allowed: frozenset[str], budget: ExecutionBudget) -> Toolkit:
    return Toolkit(tools=[SkillTool(registry, s, allowed, budget) for s in registry.visible(allowed)])


PROMPT = """你是只读差旅助手。只调用一个适合本次请求的工具，不要编造缺失字段。
高德地点查询的城市、关键词、驾车起终点必须来自原文，不得生成地点编号。
天气预报从当地当天起，覆盖范围以工具返回日期为准，city 和 region 必须来自用户原文。
金额单位为人民币元。limit 为总预算，nights 是明确住宿晚数，不能根据天数推算。
other_total 只接受明确的全程非住宿合计。酒店按每晚房价填写，nightly_cap 为每晚住宿标准。
同一行程比较多个酒店用 trip_compare。无匹配或多意图时不调用工具。"""


async def ask_one(
    model, registry: Registry, allowed: frozenset[str], message: str, budget: ExecutionBudget
) -> dict:
    """Use the model for one selection only. Return verified tool data without prose rewriting."""
    # Schedule constraints must come from explicit fields or the verified grammar.
    allowed = allowed - {"itinerary_plan", "policy_query", "web_search"}
    toolkit = as_toolkit(registry, allowed, budget)
    schemas = await toolkit.get_tool_schemas()
    if not schemas:
        raise SkillFailure(403, "forbidden", "无可用技能")
    with registry.tracing.span("skills.select", "generation") as span:
        span.set_attribute("gen_ai.request.model", model.model)
        try:
            async with asyncio.timeout(25):
                result = await model(
                    messages=[
                        SystemMsg(name="system", content=PROMPT),
                        UserMsg(name="user", content=message),
                    ],
                    tools=schemas,
                    tool_choice=ToolChoice(mode="auto"),
                )
        except (TimeoutError, APITimeoutError) as exc:
            raise SkillFailure(504, "timeout", "模型请求超时") from exc
        except Exception as exc:
            raise SkillFailure(502, "model_unavailable", "暂时无法选择技能") from exc
        record_usage(span, model, result.usage)
        calls = [block for block in result.content if isinstance(block, ToolCallBlock)]
        if len(calls) != 1:
            raise SkillFailure(422, "single_task_required", "请一次提交一项支持的查询")
        call = calls[0]
        skill = registry.lookup(call.name, allowed)
        # Validate the original call before the SDK can attempt JSON repair.
        try:
            args = skill.inputs.model_validate_json(call.input)
            if isinstance(args, Budget):
                check_budget_source(args, message)
            elif isinstance(args, (PlaceQuery, RouteQuery)):
                if any(
                    value not in message
                    for value in args.model_dump(exclude_none=True).values()
                ):
                    raise UnsupportedInput()
                if isinstance(args, RouteQuery) and (
                    args.origin_id
                    or args.destination_id
                    or message.find(args.origin) >= message.rfind(args.destination)
                ):
                    raise UnsupportedInput()
            elif isinstance(args, WeatherQuery):
                if args.city not in message or (args.region and args.region not in message):
                    raise UnsupportedInput()
            else:
                raise UnsupportedInput()
        except (UnsupportedInput, ValidationError) as exc:
            raise SkillFailure(422, "unverified", "无法核对技能参数，请补充信息") from exc

    call = call.model_copy(update={"input": args.model_dump_json(exclude_unset=True)})
    async for response in toolkit.call_tool(call, AgentState()):
        if isinstance(response, ToolResponse):
            if response.state == ToolResultState.SUCCESS and "result" in response.metadata:
                return {"skill": call.name, "result": response.metadata["result"]}
            if "code" in response.metadata:
                raise SkillFailure(
                    response.metadata["status"],
                    response.metadata["code"],
                    response.content[0].text,
                )
    raise SkillFailure(502, "tool_error", "无法获取技能结果")
