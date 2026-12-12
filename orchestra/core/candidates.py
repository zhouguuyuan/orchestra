"""候选（Candidate）——路由的最小单位。

magpie 的基础把「用谁」拆成一个五元组：**provider × key/account × model ×
入口协议 × 出口协议**。旧基础把 provider 和「这条腿说哪种协议」焊死，
于是同一个账号的两个入口被迫写成两个 provider，各记一本额度账。

本模块只回答一个纯问题：**这条腿能不能接这次请求，若能，出口是什么。**

三种情形：

  native      —— 适配器协议 == 入口协议（旧行为，字节直通）
  endpoint    —— provider 声明了该入口协议的原生 base_url（同一把 key，
                 例如 DeepSeek 的 /anthropic），仍算 native
  translate   —— 出口协议不同，需要 IR + codec 转换（显式 `translate: true`）

⛔ 默认**不**翻译：既有配置里一个 openai 腿从来没有接过 anthropic 请求，
   自动打开会悄悄改变路由结果。翻译是逐 provider 显式开启的能力。
"""
from __future__ import annotations

from dataclasses import dataclass

from ..providers import protocol_of
from ..types import ModelSpec, ProviderSpec


@dataclass(frozen=True)
class Outbound:
    # 上游说哪种协议
    protocol: str
    # 是否需要 codec 转换
    translates: bool
    # 该协议的原生入口；None = 用 provider 自己的 base_url
    base_url: str | None = None


def outbound_for(spec: ProviderSpec, inbound: str) -> Outbound | None:
    """这条腿能不能接 `inbound`；不能则 None。"""
    try:
        native = protocol_of(spec.adapter)
    except ValueError:
        return None

    # provider 自己声明的该协议入口优先（即使与 adapter 同协议：显式配置必须生效）
    endpoint = (spec.protocols or {}).get(inbound)
    if endpoint:
        return Outbound(inbound, False, endpoint)

    if native == inbound:
        return Outbound(inbound, False)

    # Responses 的函数调用、加密推理与状态语义不能静默降级为 Chat/Messages。
    if spec.translate and "responses" not in {native, inbound}:
        return Outbound(native, True)
    return None


def reason_for(spec: ProviderSpec, inbound: str) -> str:
    """不能接时给路由层的拒绝理由（原样进 reasons / 告警）。"""
    try:
        native = protocol_of(spec.adapter)
    except ValueError as exc:
        return str(exc)
    if "responses" in {native, inbound}:
        return "Responses 不支持隐式跨协议转换；请声明所需协议的原生 protocols 入口或选择匹配的 adapter"
    return (
        f"协议不匹配（请求 {inbound} / 适配器 {spec.adapter}）；"
        f"如要跨协议转换，在 provider 上设 translate: true"
    )


@dataclass(frozen=True)
class Candidate:
    """一条可路由的腿。排序/准入仍由 Router 负责，本对象只带身份。"""

    spec: ProviderSpec
    model: ModelSpec
    outbound: Outbound

    @property
    def provider_id(self) -> str:
        return self.spec.id
