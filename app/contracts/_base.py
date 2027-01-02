"""모듈 간 데이터에 공통으로 적용하는 검증 규칙."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

# 원본 식별자와 사용자 입력은 그대로 두고 공백뿐인 문자열만 거부한다.
NonBlank = Annotated[str, Field(pattern=r"\S")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
