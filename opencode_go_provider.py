"""OpenCode Go provider transport, policy and accounting helpers.

OpenCode Go's OpenAI-compatible endpoint serves DeepSeek V4.1 Flash under the
wire id ``deepseek-v4.1-flash`` at list prices, doubled during DeepSeek's
weekday peak windows.  It is request/response and policy logic only: importing
this module performs no IO, reads no credentials, and sends no request.

The Go plan is bounded like GOAT.  A production client identifies itself with
the engine's own User-Agent and sends a stable ``x-opencode-session`` per
chapter; no request or header is disguised as another client.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager

from benchmark_longitudinal_config import CHAT_COMPLETIONS_PATH
from benchmark_longitudinal_g7d_accounting_policy import (
    DEEPSEEK_MODEL_ID,
    account_provider_usage,
    pricing_snapshot as _frozen_pricing_snapshot,
)
from benchmark_longitudinal_provider import (
    ModelReasoningCapability,
    ProviderRequestIdentity,
    ReasoningLevelBinding,
    accept_provider_response,
    build_provider_request,
    normalize_provider_response,
)
from production_provider_contract import (
    ACCOUNTING_OPENCODE_GO_ALLOWANCE,
    OPENCODE_GO_API_KEY_ENV,
    OPENCODE_GO_BASE_URL,
    OPENCODE_GO_DEEPSEEK_V41_FLASH,
    OPENCODE_GO_PRICING_VERSION,
    OPENCODE_GO_TRANSLATION_COMPLETION_TOKENS,
    OPENCODE_GO_TRANSLATION_REASONING_EFFORT,
    PRICING_UNIT_OPENCODE_GO,
    PROVIDER_OPENCODE_GO,
)

OPENCODE_GO_POLICY_REVISION = "opencode-go-production-low-50k-unbounded-auxiliary-v1"
OPENCODE_GO_WIRE_POLICY_REVISION = "opencode-go-auxiliary-wire-provider-unbounded-v1"
OPENCODE_GO_ACCOUNTING_POLICY_REVISION = "opencode-go-allowance-accounting-v1"
OPENCODE_GO_REVIEWED_DATE = "2026-12-15"
# Published limit/context metadata from https://opencode.ai/inference/go/v1/models.
OPENCODE_GO_CONTEXT_TOKENS = 1_000_000
OPENCODE_GO_OUTPUT_TOKENS = 384_000
OPENCODE_GO_NEAR_CEILING_TOLERANCE = 64

# The Go model metadata lists low/high/max reasoning efforts. Production
# primary translation uses ``low``; the standalone reviewer uses ``low`` or
# ``high`` (both carry the exact ``reasoning_effort`` chat-completions payload).
OPENCODE_GO_REASONING_CAPABILITY = ModelReasoningCapability(
    model_id=OPENCODE_GO_DEEPSEEK_V41_FLASH,
    verified=True,
    bindings=(
        ReasoningLevelBinding(level="low", wire_payload=(("reasoning_effort", "low"),)),
        ReasoningLevelBinding(level="high", wire_payload=(("reasoning_effort", "high"),)),
    ),
)


def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_json(value) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def opencode_go_policy_identity() -> dict:
    return dict(
        schema_version=2,
        revision=OPENCODE_GO_POLICY_REVISION,
        provider=PROVIDER_OPENCODE_GO,
        wire_model=OPENCODE_GO_DEEPSEEK_V41_FLASH,
        reasoning_effort=OPENCODE_GO_TRANSLATION_REASONING_EFFORT,
        max_completion_tokens=OPENCODE_GO_TRANSLATION_COMPLETION_TOKENS,
        auxiliary_completion_policy="provider_unbounded",
        auxiliary_completion_tokens=None,
        auxiliary_wire_policy_revision=OPENCODE_GO_WIRE_POLICY_REVISION,
        max_retries=0,
        fallback=None,
        legacy_translation_max_tokens=12000,
    )


def opencode_go_policy_sha256() -> str:
    return _sha256_json(opencode_go_policy_identity())


def opencode_go_accounting_identity() -> dict:
    return dict(
        schema_version=1,
        revision=OPENCODE_GO_ACCOUNTING_POLICY_REVISION,
        provider=PROVIDER_OPENCODE_GO,
        pricing_version=OPENCODE_GO_PRICING_VERSION,
        pricing_unit=PRICING_UNIT_OPENCODE_GO,
        accounting=ACCOUNTING_OPENCODE_GO_ALLOWANCE,
        provider_invoice_claimed=False,
        source="https://opencode.ai/inference/go/v1/models",
        reviewed_date=OPENCODE_GO_REVIEWED_DATE,
        pricing_mode="utc_peak_offpeak",
        rates_per_million_tokens=dict(
            off_peak=dict(input="0.15", output="0.60", cache_read="0.003"),
            peak=dict(input="0.30", output="1.20", cache_read="0.006"),
        ),
        peak_weekdays_utc=[0, 1, 2, 3, 4],
        peak_windows_utc=[[1, 4], [6, 10]],
    )


OPENCODE_GO_ACCOUNTING_SHA256 = _sha256_json(opencode_go_accounting_identity())


def opencode_go_pricing_snapshot(request_started_utc) -> dict:
    """The Go rate in force at request start (same published prices and peak windows)."""
    snapshot = dict(_frozen_pricing_snapshot(DEEPSEEK_MODEL_ID, request_started_utc))
    snapshot.update(
        pricing_version=OPENCODE_GO_PRICING_VERSION,
        pricing_capture_date=OPENCODE_GO_REVIEWED_DATE,
        pricing_unit=PRICING_UNIT_OPENCODE_GO,
    )
    return snapshot


def _require_opencode_wire_model(model_id) -> str:
    if model_id != OPENCODE_GO_DEEPSEEK_V41_FLASH:
        raise ValueError(
            f"OpenCode Go accounting requires wire model {OPENCODE_GO_DEEPSEEK_V41_FLASH!r}, "
            f"got {model_id!r}"
        )
    return model_id


def account_opencode_go_usage(model_id, usage, request_started_utc) -> dict:
    """Plan-allowance USD accounting for one accepted OpenCode Go response."""
    _require_opencode_wire_model(model_id)
    stats = dict(account_provider_usage(DEEPSEEK_MODEL_ID, usage, request_started_utc))
    stats.update(
        pricing_version=OPENCODE_GO_PRICING_VERSION,
        pricing_capture_date=OPENCODE_GO_REVIEWED_DATE,
        pricing_unit=PRICING_UNIT_OPENCODE_GO,
        pricing_mode="opencode_go_public_ratecard_snapshot",
    )
    return stats


def opencode_go_completion_exposure(request, *, prompt_upper: int) -> dict:
    """Conservative financial exposure bound; never inserted into the wire request."""
    if type(prompt_upper) is not int or prompt_upper < 1:
        raise ValueError("invalid conservative prompt estimate")
    if "max_tokens" in request:
        raise ValueError("legacy cap must not reach authorization")
    if "max_completion_tokens" in request:
        ceiling = request["max_completion_tokens"]
        if type(ceiling) is not int or ceiling < 1:
            raise ValueError("invalid explicit completion ceiling")
        return dict(
            revision="explicit-completion-exposure-v1",
            prompt_upper=prompt_upper,
            completion_upper=ceiling,
            capability_source=None,
        )
    if (
        request.get("model") != OPENCODE_GO_DEEPSEEK_V41_FLASH
        or request.get("reasoning_effort") != OPENCODE_GO_TRANSLATION_REASONING_EFFORT
    ):
        raise ValueError("OpenCode Go unbounded authorization provider/model/effort drift")
    if prompt_upper > OPENCODE_GO_CONTEXT_TOKENS:
        raise ValueError("request outside conservative context envelope")
    # The context bound is used for both prompt and completion exposure, as in
    # the GOAT policy: subtracting the estimated prompt is forbidden.
    return dict(
        revision="provider-hard-bound-exposure-v1",
        prompt_upper=OPENCODE_GO_CONTEXT_TOKENS,
        completion_upper=OPENCODE_GO_CONTEXT_TOKENS,
        capability_source=dict(
            provider=PROVIDER_OPENCODE_GO,
            model=OPENCODE_GO_DEEPSEEK_V41_FLASH,
            context_tokens=OPENCODE_GO_CONTEXT_TOKENS,
            output_tokens=OPENCODE_GO_OUTPUT_TOKENS,
            source="https://opencode.ai/inference/go/v1/models",
            reviewed_date=OPENCODE_GO_REVIEWED_DATE,
        ),
    )


def opencode_go_translation_completion_budget(*, logical_operation, requested_tokens, reasoning_effort):
    if (
        logical_operation != "translation"
        or reasoning_effort != OPENCODE_GO_TRANSLATION_REASONING_EFFORT
        or type(requested_tokens) is not int
        or requested_tokens not in (12000, OPENCODE_GO_TRANSLATION_COMPLETION_TOKENS)
    ):
        raise ValueError("production OpenCode Go translation controls drift")
    return OPENCODE_GO_TRANSLATION_COMPLETION_TOKENS


def build_opencode_go_request(*, messages, max_output_tokens, request_extras=None) -> dict:
    return build_provider_request(
        model=OPENCODE_GO_DEEPSEEK_V41_FLASH,
        messages=messages,
        max_output_tokens=max_output_tokens,
        request_extras=request_extras,
        reasoning_capability=OPENCODE_GO_REASONING_CAPABILITY,
        reasoning_level=OPENCODE_GO_TRANSLATION_REASONING_EFFORT,
    )


def build_opencode_go_request_identity(*, request_body, base_url=OPENCODE_GO_BASE_URL) -> ProviderRequestIdentity:
    if not isinstance(request_body, dict):
        raise ValueError("OpenCode Go request body must be a mapping")
    if base_url != OPENCODE_GO_BASE_URL:
        raise ValueError(
            "OpenCode Go transport must use exactly the OpenCode Go base URL "
            f"{OPENCODE_GO_BASE_URL!r}; refusing {base_url!r}"
        )
    requested_model = request_body.get("model")
    if not isinstance(requested_model, str) or not requested_model.strip():
        raise ValueError("OpenCode Go request body must carry a non-empty exact model identity")
    return ProviderRequestIdentity(
        provider=PROVIDER_OPENCODE_GO,
        base_url=base_url,
        endpoint_path=CHAT_COMPLETIONS_PATH,
        requested_model=requested_model,
        request_sha256=_sha256_json(request_body),
    )


def reasoning_only_as_empty(raw):
    """OpenCode Go answers with content None when reasoning spent every completion token
    (finish_reason "length"). Read that content as "", so the answer is accounted and every
    caller sees an empty answer it can recover from (translation cap recovery, review retry)
    instead of a malformed response. The durable raw response is never changed."""
    choices = raw.get("choices") if isinstance(raw, dict) else None
    if (isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict)
            and choices[0].get("finish_reason") == "length"
            and isinstance(choices[0].get("message"), dict) and choices[0]["message"].get("content") is None):
        return {**raw, "choices": [{**choices[0], "message": {**choices[0]["message"], "content": ""}}]}
    return raw


def normalize_opencode_go_response(raw_response, *, request_identity):
    return normalize_provider_response(reasoning_only_as_empty(raw_response), request_identity=request_identity)


def accept_opencode_go_response(request_identity, normalized):
    return accept_provider_response(request_identity, normalized)


def opencode_go_session_id(novel_id, chapter) -> str:
    """Stable ``ses_`` session id for one chapter's translation conversation."""
    key = f"opencode-go:{novel_id}:{int(chapter)}"
    return "ses_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def engine_user_agent() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        engine_version = version("noveltranslator")
    except PackageNotFoundError:
        engine_version = "dev"
    return f"NovelTranslator/{engine_version} (production; batch translation)"


def _default_client_factory(**kwargs):
    from openai import OpenAI
    return OpenAI(**kwargs)


def create_opencode_go_client(*, api_key, client_factory=None):
    """Construct the OpenCode Go client with an explicitly injected key."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("OpenCode Go API key must be injected explicitly at runtime")
    factory = client_factory if client_factory is not None else _default_client_factory
    return factory(
        api_key=api_key,
        base_url=OPENCODE_GO_BASE_URL,
        max_retries=0,
        timeout=600,
        default_headers={"User-Agent": engine_user_agent()},
    )


def send_opencode_go_request_once(client, request_body, *, session_id: str):
    """Exactly one raw OpenCode Go request; no retries and no fallback."""
    if client is None:
        raise ValueError("an OpenCode Go provider client is required")
    if not isinstance(request_body, dict):
        raise ValueError("OpenCode Go request body must be a mapping")
    if "extra_headers" in request_body:
        raise ValueError("OpenCode Go request body must not carry extra_headers")
    if not isinstance(session_id, str) or not session_id.startswith("ses_"):
        raise ValueError("OpenCode Go requires a stable ses_ session id")
    return client.chat.completions.create(
        **dict(request_body),
        extra_headers={"x-opencode-session": session_id},
    )


@contextmanager
def opencode_go_api_key_scope():
    """Yield the Console API key from the environment (or repository .env) without logging it."""
    key = os.environ.get(OPENCODE_GO_API_KEY_ENV, "").strip()
    if not key:
        from dotenv import load_dotenv
        load_dotenv()
        key = os.environ.get(OPENCODE_GO_API_KEY_ENV, "").strip()
    if not key:
        raise RuntimeError(
            f"{OPENCODE_GO_API_KEY_ENV} was not found in the environment or .env"
        )
    try:
        yield key
    finally:
        key = None


def bind_opencode_go_auxiliary_checkpoint(value, identity):
    from production_saved_checkpoint_identity import _finalize_identity
    value = dict(value)
    value.pop("identity_sha256", None)
    value["provider_identity"] = identity
    if identity.get("auxiliary_completion_policy") == "provider_unbounded":
        value["wire_completion_policy"] = dict(
            revision=OPENCODE_GO_WIRE_POLICY_REVISION,
            auxiliary_completion_policy="provider_unbounded",
            auxiliary_completion_tokens=None,
        )
    else:
        value["wire_max_completion_tokens"] = identity["auxiliary_completion_tokens"]
    return _finalize_identity(value)
