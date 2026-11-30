from __future__ import annotations

from pydantic import BaseModel, Field, FiniteFloat


class AddWatchRequest(BaseModel):
    code: str = Field(..., examples=["300308.SZ"])
    alert_enabled: bool = True
    alert_threshold_pct: float = 3.0
    strategy_push_enabled: bool = True


class UpdateWatchRequest(BaseModel):
    """Only explicitly supplied values are applied."""

    alert_enabled: bool = True
    alert_threshold_pct: FiniteFloat = 3.0
    strategy_push_enabled: bool = True
    display_order: int = 0


class NewsLlmConfigRequest(BaseModel):
    provider: str = Field("deepseek", min_length=1, max_length=64)
    api_base_url: str = Field("https://api.deepseek.com", min_length=1)
    model: str = Field("deepseek-v4-flash", min_length=1, max_length=128)
    api_key: str | None = None
    clear_api_key: bool = False
    prompt_preset: str = Field("default", min_length=1, max_length=64)
    custom_prompt: str | None = None


class PaperAccountRequest(BaseModel):
    owner_name: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    phone: str = Field(..., min_length=1, max_length=32)
    captcha_id: str = Field(..., min_length=1, max_length=128)
    captcha_code: str = Field(..., min_length=1, max_length=16)


class PaperCaptchaRequest(BaseModel):
    phone: str = Field(..., min_length=1, max_length=32)


class PaperLoginRequest(BaseModel):
    owner_name: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)


class PaperAdminLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)


class PaperAdminAccountUpdateRequest(BaseModel):
    status: str = Field(..., pattern="^(active|suspended)$")


class PaperOrderRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)
    side: str = Field(..., pattern="^(buy|sell)$")
    order_type: str = Field("market", pattern="^(market|limit|take_profit|stop_loss)$")
    quantity: int = Field(..., gt=0)
    limit_price: float | None = Field(None, gt=0)
    trigger_price: float | None = Field(None, gt=0)
