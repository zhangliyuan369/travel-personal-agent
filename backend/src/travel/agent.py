"""Optional AgentScope dependency. The model client is shared, agent state is not."""

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.middleware import MiddlewareBase
from agentscope.model import OpenAIChatModel

from .telemetry import Telemetry


class ModelTrace(MiddlewareBase):
    def __init__(self, telemetry: Telemetry, label: str):
        self.label = label
        self.telemetry = telemetry

    async def on_model_call(self, agent, input_kwargs, next_handler):
        with self.telemetry.span(f"{self.label}.model", "generation") as span:
            span.set_attribute("gen_ai.request.model", input_kwargs["current_model"].model)
            result = await next_handler()
            if result.usage is not None:
                span.set_attribute("gen_ai.usage.input_tokens", result.usage.input_tokens)
                span.set_attribute("gen_ai.usage.output_tokens", result.usage.output_tokens)
            return result


def extraction_agent(
    model: OpenAIChatModel, prompt: str, telemetry: Telemetry, label: str
) -> Agent:
    return Agent(
        name=f"{label.title()}Agent",
        system_prompt=prompt,
        model=model,
        middlewares=[ModelTrace(telemetry, label)],
        context_config=ContextConfig(compression_tool_enabled=False),
        injection_config=InjectionConfig(inject_runtime_state=False),
        # No free-form iterations. The only allowed step is the required schema response.
        react_config=ReActConfig(
            max_iters=0,
            structured_output_grace_iters=1,
            interruption_raise_cancelled_error=True,
        ),
    )
