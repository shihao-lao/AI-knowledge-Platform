"""单轮评测数据，仅保存调用结果和用量，不收集对话、检索内容或密钥。"""

from dataclasses import dataclass, field


@dataclass
class CoachTrace:
    tools: list[str] = field(default_factory=list)
    failed_tools: int = 0
    stages: list[str] = field(default_factory=list)
    usage_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def record_tool(self, name: str, result: dict) -> None:
        self.tools.append(name)
        self.failed_tools += int("error" in result)

    def record_usage(self, usage) -> None:
        if usage is None or usage.prompt_tokens is None or usage.completion_tokens is None:
            return
        self.usage_count += 1
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens

    @property
    def complete_usage(self) -> bool:
        return bool(self.stages) and self.usage_count == len(self.stages)
