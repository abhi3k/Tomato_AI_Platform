from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Policy = Literal["cheapest", "fastest", "best_quality"]


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]]
    stream: bool = False


class EvalTeamRequest(BaseModel):
    rpm: int | None = Field(default=None, gt=0)
    budget_inr: Decimal | None = Field(default=None, gt=0)
    token_budget: int | None = Field(default=None, gt=0)
    blocked_topics: list[str] | None = None
    default_policy: Policy = "cheapest"


class EvalTeamResponse(BaseModel):
    api_key: str


class PromptCreateRequest(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=200)
    content: str = Field(min_length=1, max_length=20000)


class PromptResponse(BaseModel):
    slug: str
    version: int
    content: str
    active: bool


class EvalDatasetItem(BaseModel):
    input: str = Field(min_length=1, max_length=10000)
    expected_output: str = Field(min_length=1, max_length=10000)


class EvalRunRequest(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=200)
    v1: int = Field(gt=0)
    v2: int = Field(gt=0)
    dataset: list[EvalDatasetItem] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def versions_must_differ(self) -> "EvalRunRequest":
        if self.v1 == self.v2:
            raise ValueError("v1 and v2 must refer to different prompt versions")
        return self


class AgentChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    api_key: str = Field(min_length=1, max_length=512)
