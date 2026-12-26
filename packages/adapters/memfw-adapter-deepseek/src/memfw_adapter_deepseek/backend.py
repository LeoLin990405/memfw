"""DeepSeek chat-completions backend for the memfw conversation worker (``conv-v2``).

What it sends: one ``POST {base_url}/chat/completions`` per task, with a
system message (the ``conv-v2`` instructions from the ports) and a user
message (the task data, which the worker has already redacted), JSON response
mode, ``temperature`` 0 and a capped ``max_tokens``. When ``reasoning`` is
``disabled``, the body also carries ``thinking`` set to ``{"type": "disabled"}``.
The default ``reasoning`` adds no field. Nothing else: no ids, no
paths, no app names beyond what the redacted data holds.

Key handling: the API key is read only from the ``DEEPSEEK_API_KEY``
environment variable, once, by :func:`factory`. It is never read from a file
or from ``vault.yaml`` (an ``api_key`` option is refused), never logged, and
never part of a ``repr``, an exception message or a report. Errors carry
short codes only.

Budget: each backend instance (one worker run) has a token budget and a cost
budget. Before a request the reservation (estimated input plus ``max_tokens``)
must fit both. Every received HTTP 200 is settled once before the body is
validated. Trusted usage (two JSON integers from 0 through 2^53-1) is charged
as reported. Missing, non-integer, out-of-range, or undecodable usage,
including a decode-depth error, is charged the reservation. When a request
would not fit, :class:`BackendBudgetExhausted` stops the run and the worker
leaves the job queued for the next one.

A request that timed out or broke off may still have been billed, so each such
attempt is charged its reservation, and every retry must fit the budget again.
The same charge is used when an HTTP 200 cannot be trusted: the body is over
the 1 MiB read cap, the body is not a JSON object, ``usage`` is missing or not
a pair of in-range JSON integers, or decoding fails. That attempt does not
stop the run by itself. The next attempt sees the charge and stops only when
it no longer fits.

Retries: HTTP 429 and 5xx (and network errors or timeouts) are retried with
exponential backoff (``Retry-After`` is honoured up to the cap). When the
retries are used up the run stops with :class:`BackendUnavailable`
(``transient``): the worker re-queues the job without spending one of its
attempts. Other 4xx are not retried (:class:`DeepSeekError`). 401/403 raise
:class:`BackendUnavailable` (``auth``). The worker may call
:meth:`DeepSeekBackend.limit_time` with the seconds left in its run; a request
or backoff that would overrun it stops the run (``deadline``).

Host: only ``https://api.deepseek.com`` (:data:`ALLOWED_BASE_URLS`), or plain
http to a loopback address for local tests. Redirects are refused, so the key
is never sent to another host.

Prices: the per-million-token defaults are placeholders, not the provider's
current prices; the operator must set ``price_in_per_mtok`` and
``price_out_per_mtok`` for the cost budget to mean anything. Prices, the
running cost and the cost limit are ``Decimal`` values. A price above 1000
USD per million tokens is ``bad_option`` at load.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, replace
from decimal import (
    MIN_EMIN,
    ROUND_CEILING,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Any
from urllib.parse import urlsplit

from ._ports import (
    TAG_PROMPT_VERSION,
    TAG_TASKS,
    BackendBudgetExhausted,
    BackendUnavailable,
    ModelReply,
    render_tag_prompt,
)

__version__ = "0.1.5"

KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_BASE_URL = "https://api.deepseek.com"
#: The only remote endpoints the key may be sent to (anything else is refused, so
#: editing vault.yaml cannot redirect the key to another host).
ALLOWED_BASE_URLS = frozenset({DEFAULT_BASE_URL})
# Model id. On 2026-11-21 the provider's price page no longer lists
# "deepseek-chat". The names on that page are "deepseek-flash"
# (DeepSeek-V4.1-Flash-1017) and "deepseek-v4-pro".
# price_in_per_mtok and price_out_per_mtok below are placeholders kept from
# before that date. They are not a reading of the 2026-11-21 page. Set both
# from the operator's own copy of the page.
DEFAULT_MODEL = "deepseek-flash"
USER_AGENT = f"memfw-adapter-deepseek/{__version__}"
RESPONSE_BYTES = 1 << 20
#: Options that would put a credential in configuration: always refused.
FORBIDDEN_OPTIONS = frozenset({"api_key", "key", "token", "authorization", "password"})


class DeepSeekError(RuntimeError):
    """A request failed after its retries. ``code`` (e.g. ``http_503``) is all it carries."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Settings:
    """Everything but the key. Prices are USD per million tokens. The defaults are
    PLACEHOLDERS, not verified current prices: set both from the provider's price
    list (cache-hit discounts are ignored, so cost is over-estimated)."""

    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    timeout: float = 60.0
    max_retries: int = 3
    backoff: float = 1.0
    max_backoff: float = 30.0
    max_output_tokens: int = 512
    max_run_tokens: int = 400_000
    max_run_cost_usd: Decimal = Decimal("0.50")
    # Placeholder USD per million tokens, kept from before 2026-11-21.
    # Not a reading of the provider's price page on that date. Set both.
    # Each must be a finite non-negative Decimal and at most 1000.
    price_in_per_mtok: Decimal = Decimal("0.28")
    price_out_per_mtok: Decimal = Decimal("0.42")
    #: ``default`` leaves the request body unchanged. ``disabled`` adds the
    #: provider's thinking switch. Any other value is ``config_error``.
    reasoning: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model or len(self.model) > 64:
            raise BackendUnavailable("bad_option")
        _check_base_url(self.base_url)
        for name in ("timeout", "backoff", "max_backoff"):
            number = _finite_number(getattr(self, name))
            if number is None or number < 0:
                raise BackendUnavailable("bad_option")
        timeout = _finite_number(self.timeout)
        if timeout is None or timeout <= 0:
            raise BackendUnavailable("bad_option")
        for name in ("price_in_per_mtok", "price_out_per_mtok"):
            price = _money(getattr(self, name))
            if price is None or price > _MAX_RATE_USD:
                raise BackendUnavailable("bad_option")
            object.__setattr__(self, name, price)
        cost_cap = _money(self.max_run_cost_usd)
        if cost_cap is None:
            raise BackendUnavailable("bad_option")
        object.__setattr__(self, "max_run_cost_usd", cost_cap)
        for name in ("max_retries", "max_output_tokens", "max_run_tokens"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BackendUnavailable("bad_option")
        if self.max_output_tokens < 1 or self.max_output_tokens > 393216 or self.max_retries > 10:
            raise BackendUnavailable("bad_option")
        if not isinstance(self.reasoning, str) or self.reasoning not in {"default", "disabled"}:
            raise BackendUnavailable("config_error")

    @classmethod
    def from_options(cls, options: Mapping[str, Any] | None) -> Settings:
        options = dict(options or {})
        if FORBIDDEN_OPTIONS & {str(name).lower() for name in options}:
            # Keys come from the environment only, never from vault.yaml.
            raise BackendUnavailable("key_in_config")
        known = {item.name for item in fields(cls)}
        if set(options) - known:
            raise BackendUnavailable("bad_option")
        return replace(cls(), **options)


def _check_base_url(url: Any) -> None:
    """One of :data:`ALLOWED_BASE_URLS`, or plain http to a loopback host (local tests)."""

    if not isinstance(url, str) or len(url) > 200:
        raise BackendUnavailable("bad_base_url")
    if url.rstrip("/") in ALLOWED_BASE_URLS:
        return
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        raise BackendUnavailable("bad_base_url")
    if parts.scheme == "http" and _loopback(parts.hostname):
        return
    raise BackendUnavailable("bad_base_url")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Key:
    """Holds the key; prints as ``***`` and cannot be pickled or compared."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def header(self) -> str:
        return f"Bearer {self._value}"

    def __repr__(self) -> str:
        return "***"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("the API key cannot be pickled")

    def __eq__(self, other: object) -> bool:
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the Authorization header must not follow it elsewhere."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def estimate_tokens(text: str) -> int:
    """A conservative token estimate (about 3 characters per token, CJK about 1)."""

    wide = sum(1 for char in text if ord(char) > 0x2E80)
    return 1 + (len(text) - wide) // 3 + wide


def _finite_number(value: Any) -> float | None:
    """A finite float, or ``None`` when ``value`` cannot be one.

    ``float(10**309)`` raises ``OverflowError``. That integer is not a finite
    price; callers map ``None`` to ``bad_option`` instead of letting the
    exception out of ``status``.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


# USD per million tokens. Above this the load is bad_option, before any call.
_MAX_RATE_USD = Decimal("1000")

# Adapter-owned context. Comparison and totals do not use the caller's
# precision or traps. Precision stays 1000 digits. Rounding is ceiling and the
# exponent floor is the decimal module's minimum, so a positive price cannot
# underflow to 0 and a product past 1000 digits cannot round down onto a cap.
# An exact value, including a cost equal to the cap, is unchanged.
_MONEY = Context(prec=1000, rounding=ROUND_CEILING, Emin=MIN_EMIN, Emax=999999, traps=[])


def _money(value: Any) -> Decimal | None:
    """A finite non-negative amount, or ``None``.

    A ``str`` (the vault's original scalar text) and an ``int`` build an exact
    ``Decimal`` inside :data:`_MONEY`. A ``float`` is only an in-process value
    that has already been rounded; disk YAML must not arrive as one. ``NaN``
    and infinities are ``None``.
    """

    if isinstance(value, bool):
        return None
    try:
        with localcontext(_MONEY):
            if isinstance(value, Decimal):
                number = value
            elif isinstance(value, int):
                number = Decimal(value)
            elif isinstance(value, float):
                if not math.isfinite(value):
                    return None
                number = Decimal(str(value))
            elif isinstance(value, str):
                number = Decimal(value.strip())
            else:
                return None
            if not number.is_finite() or number < 0:
                return None
            return number
    except (InvalidOperation, ValueError):
        return None


def _usage_tokens(usage: Any) -> tuple[int, int] | None:
    """Reported prompt and completion tokens, or ``None`` when they are not trustworthy."""

    if not isinstance(usage, dict):
        return None
    try:
        raw_in = usage["prompt_tokens"]
        raw_out = usage["completion_tokens"]
    except KeyError:
        return None
    tokens_in = _token_count(raw_in)
    tokens_out = _token_count(raw_out)
    if tokens_in is None or tokens_out is None:
        return None
    return tokens_in, tokens_out


# JSON integers above this are not unique in IEEE-754. They are not trusted,
# and they are not written into a summary row.
_MAX_TRUSTED_TOKEN = (1 << 53) - 1


def _token_count(raw: Any) -> int | None:
    """A JSON integer in ``0 .. 2**53 - 1``, or ``None``.

    ``json.loads`` has already turned the literal into a Python value. A float
    (``1.0``, a fraction, ``-1e-324``, ``NaN``, ``Infinity``) is not an integer
    literal. A bool, string, array, negative, or integer above ``2**53 - 1``
    is not either. One ``None`` makes the whole usage untrusted, so the caller
    bills the reservation and does not store ``raw``.
    """

    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    if raw < 0 or raw > _MAX_TRUSTED_TOKEN:
        return None
    return raw


class _UntrustedInt:
    """A JSON integer literal outside ``0 .. 2**53 - 1``. Not a Python ``int``."""

    __slots__ = ()


def _parse_int(literal: str) -> int | _UntrustedInt:
    """Trust decision for one JSON integer literal.

    The sign and the digit length come first. More than 16 digits is out of
    range and is not passed to ``int``. The literal ``-0`` is numeric 0 and
    is trusted. Any other sign is not an integer in ``0 .. 2**53 - 1``.
    The process integer-digit limit is left unchanged.
    """

    if literal == "-0":
        return 0
    if not literal.isascii() or not literal.isdigit() or len(literal) > 16:
        return _UntrustedInt()
    value = int(literal)
    if value > _MAX_TRUSTED_TOKEN:
        return _UntrustedInt()
    return value


def _loads_response(raw: bytes) -> Any:
    """Parse one capped HTTP body.

    Integer literals go through :func:`_parse_int` for this call only. The
    process digit cap is not read or written. A literal longer than 16 digits
    stays untrusted and is not converted, so a 4301-digit token count does not
    abort a legal summary. ``RecursionError`` is left for the caller: Python
    3.11 raises it on deeply nested usage metadata.
    """

    return json.loads(raw.decode("utf-8"), parse_int=_parse_int)


Opener = Callable[[urllib.request.Request, float], Any]


class DeepSeekBackend:
    """A ``conv-v2`` :class:`~memfw.ports.models.ModelBackend` over DeepSeek's API."""

    local = False
    # 0 is a measured count. The worker must not replace it with an estimate.
    reports_usage = True
    prompt_version = TAG_PROMPT_VERSION
    tasks = TAG_TASKS

    def __init__(
        self,
        settings: Settings,
        *,
        key: str,
        opener: Opener | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(key, str) or not key.strip():
            raise BackendUnavailable("missing_key")
        self.settings = settings
        self.name = f"deepseek:{settings.model}"
        self._key = _Key(key.strip())
        self._sleep = sleep
        self._clock = clock
        self._deadline: float | None = None
        self._opener = opener or self._default_opener(settings.base_url)
        self.requests = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost_usd = Decimal(0)
        self.stopped = ""
        self.summary_language = "zh"
        self.project_names: tuple[str, ...] = ()

    @property
    def max_output_tokens(self) -> int:
        """Completion cap the worker passes to :meth:`run`.

        The request body still clamps to :attr:`Settings.max_output_tokens`.
        """

        return self.settings.max_output_tokens

    def bind_labels(self, *, language: str, projects: tuple[str, ...]) -> None:
        """Summary language and canonical project names for the next prompts.

        The alias map stays in the worker. This method receives canonical names
        only, and it never reads a key.
        """

        if not isinstance(language, str) or not language.strip() or len(language.strip()) > 16:
            raise BackendUnavailable("bad_option")
        if not isinstance(projects, tuple) or any(not isinstance(name, str) for name in projects):
            raise BackendUnavailable("bad_option")
        self.summary_language = language.strip().lower()
        self.project_names = projects

    def __repr__(self) -> str:
        settings = self.settings
        return f"DeepSeekBackend(model={settings.model!r}, base_url={settings.base_url!r})"

    @staticmethod
    def _default_opener(base_url: str) -> Opener:
        handlers: list[Any] = [_NoRedirect()]
        if _loopback(urlsplit(base_url).hostname or ""):
            handlers.append(urllib.request.ProxyHandler({}))  # never proxy a local test server
        built = urllib.request.build_opener(*handlers)
        return lambda request, timeout: built.open(request, timeout=timeout)

    def limit_time(self, seconds: float) -> None:
        """Bound the next :meth:`run` (attempts, backoff) to ``seconds`` from now."""

        self._deadline = self._clock() + max(0.0, float(seconds))

    def _time_left(self) -> float | None:
        return None if self._deadline is None else self._deadline - self._clock()

    # -- budget ---------------------------------------------------------------------

    def _cost(self, tokens_in: int, tokens_out: int) -> Decimal:
        with localcontext(_MONEY):
            return (
                Decimal(tokens_in) * self.settings.price_in_per_mtok
                + Decimal(tokens_out) * self.settings.price_out_per_mtok
            ) / Decimal(1_000_000)

    def _reserve(self, estimate_in: int, max_out: int) -> None:
        reservation_tokens = estimate_in + max_out
        tokens = self.tokens_in + self.tokens_out + reservation_tokens
        token_oversized = reservation_tokens > self.settings.max_run_tokens
        with localcontext(_MONEY):
            reservation_cost = self._cost(estimate_in, max_out)
            cost_oversized = reservation_cost > self.settings.max_run_cost_usd
            cost_over = self.cost_usd + reservation_cost > self.settings.max_run_cost_usd
        if tokens > self.settings.max_run_tokens:
            code = "backend_tokens"
            oversized = token_oversized or cost_oversized
        elif cost_over:
            code = "backend_cost"
            oversized = cost_oversized
        else:
            return
        self.stopped = code
        stopped = BackendBudgetExhausted(code)
        stopped.oversized = oversized
        raise stopped

    def usage(self) -> dict[str, Any]:
        """This run's counts (no text).

        The six-digit display rounding is half-even inside :data:`_MONEY`,
        not the caller's precision or traps, and not the ceiling mode used
        for the reservation. The ledger itself stays a ``Decimal``.
        """

        with localcontext(_MONEY):
            shown = float(self.cost_usd.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN))
        return {
            "requests": self.requests,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": shown,
            "stopped": self.stopped,
        }

    # -- the call ---------------------------------------------------------------------

    def request_body(self, task: str, data: dict[str, Any], *, max_tokens: int) -> dict[str, Any]:
        """The exact JSON body sent for ``task`` (public so its shape can be checked)."""

        if task not in TAG_TASKS:
            raise ValueError(f"deepseek backend does not take task {task}")
        system, user = render_tag_prompt(
            task, data, language=self.summary_language, projects=self.project_names
        )
        body = {
            "model": self.settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": max(1, min(int(max_tokens), self.settings.max_output_tokens)),
            "temperature": 0,
            "stream": False,
        }
        if self.settings.reasoning == "disabled":
            body["thinking"] = {"type": "disabled"}
        return body

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        body = self.request_body(task, data, max_tokens=max_tokens)
        prompt_text = "".join(str(message["content"]) for message in body["messages"])
        worst = (estimate_tokens(prompt_text), int(body["max_tokens"]))
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        reply = self._post(payload, worst)
        # Settle this HTTP 200 once, before the body is accepted or rejected.
        trusted = _usage_tokens(reply.get("usage"))
        tokens_in, tokens_out = worst if trusted is None else trusted
        self._charge(tokens_in, tokens_out)
        try:
            choice = reply["choices"][0]
            content = choice["message"]["content"]
            finish = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise DeepSeekError("bad_response") from None
        finish_reason = finish.strip()[:32] if isinstance(finish, str) else ""
        # A length stop is truncation even when the provider sends JSON null.
        # The worker records ``truncated`` and stores no summary.
        if content is None and finish_reason == "length":
            content = ""
        if not isinstance(content, str):
            raise DeepSeekError("bad_response")
        return ModelReply(
            text=content,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            finish_reason=finish_reason,
        )

    def _charge(self, tokens_in: int, tokens_out: int) -> None:
        """Add one settlement, or leave the ledger untouched.

        Token counts and the cost are computed first. The three fields are
        written only after that succeeds, so a trap or arithmetic error cannot
        keep the tokens and drop the cost.
        """

        with localcontext(_MONEY):
            new_in = self.tokens_in + tokens_in
            new_out = self.tokens_out + tokens_out
            new_cost = self.cost_usd + self._cost(tokens_in, tokens_out)
        self.tokens_in = new_in
        self.tokens_out = new_out
        self.cost_usd = new_cost

    def _post(self, payload: bytes, worst: tuple[int, int]) -> dict[str, Any]:
        url = self.settings.base_url.rstrip("/") + "/chat/completions"
        attempt = 0
        while True:
            # Every attempt (retries too) must fit the budget in its worst case.
            self._reserve(*worst)
            left = self._time_left()
            if left is not None and left <= 0:
                raise BackendUnavailable("deadline")
            request = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                    "Authorization": self._key.header(),
                },
            )
            timeout = self.settings.timeout if left is None else min(self.settings.timeout, left)
            code, delay = self._attempt(request, timeout)
            del request
            if isinstance(code, dict):
                return code
            if code in {"network", "response_too_large", "bad_response"}:
                # It may have been billed. Charge this attempt and do not stop the run.
                self._charge(*worst)
            if delay is None:
                raise DeepSeekError(code)
            if attempt >= self.settings.max_retries:
                # Retryable, but the retries are used up: stop the run, keep the job.
                raise BackendUnavailable("transient")
            wait = min(self.settings.max_backoff, self.settings.backoff * (2**attempt))
            wait = max(wait, min(delay, self.settings.max_backoff))
            left = self._time_left()
            if left is not None and wait >= left:
                raise BackendUnavailable("deadline")
            self._sleep(wait)
            attempt += 1

    def _attempt(self, request: urllib.request.Request, timeout: float) -> tuple[Any, float | None]:
        """``(reply, None)``, or ``(code, retry delay or None when not retryable)``."""

        self.requests += 1
        try:
            with self._opener(request, timeout) as response:
                raw = response.read(RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            retry_after = _retry_after(exc.headers.get("Retry-After") if exc.headers else None)
            exc.close()
            if status in (401, 403):
                raise BackendUnavailable("auth") from None
            if status == 429 or 500 <= status < 600:
                return f"http_{status}", retry_after
            return f"http_{status}", None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            return "network", 0.0
        if len(raw) > RESPONSE_BYTES:
            return "response_too_large", None
        try:
            value = _loads_response(raw)
        except RecursionError:
            return "bad_response", None
        except (UnicodeDecodeError, ValueError):
            return "bad_response", None
        if not isinstance(value, dict):
            return "bad_response", None
        return value, None


def _retry_after(raw: Any) -> float:
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def factory(config: Mapping[str, Any] | None = None) -> DeepSeekBackend:
    """The backend for ``vault.yaml`` ``conversations: {backend:
    "memfw_adapter_deepseek:factory", cloud: true, options: {...}}``.

    Raises :class:`BackendUnavailable` (``missing_key``) when ``DEEPSEEK_API_KEY``
    is unset or empty; options are :class:`Settings` fields.
    """

    settings = Settings.from_options(config)
    key = os.environ.get(KEY_ENV, "")
    if not key.strip():
        raise BackendUnavailable("missing_key")
    return DeepSeekBackend(settings, key=key)
