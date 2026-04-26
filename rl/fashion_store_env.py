"""Tinker ``Env`` implementation for the Fashion Store simulator.

One ``FashionStoreRLEnv`` instance owns one in-process
``FashionstoreenvEnvironment`` seeded from ``data/episodes/<date>/`` and runs a
single 30-window episode. Inside each window the model is allowed up to
``max_tool_rounds_per_window`` (default 4) OpenAI-style tool-calling rounds
before it must emit the bundled action JSON, exactly mirroring the multi-round
flow in :mod:`infrence2`.

Per-Tinker-step contract
------------------------
- One ``Env.step(action)`` call corresponds to one assistant turn.
- ``action`` is the list of token IDs sampled from the policy. We parse it via
  the renderer's ``parse_response`` to get a ``Message`` with optional
  ``tool_calls``.
- If the model emitted ``tool_calls`` and we still have rounds left, we execute
  each tool against the in-process env, append assistant + tool messages, and
  return a new ``ModelInput`` with ``reward=0.0`` and ``episode_done=False``.
- Otherwise we parse the text content as the bundled action JSON, advance the
  inner env one decision window, and return ``StepResult(reward=env_reward,
  episode_done=...)``. On the terminal turn we additionally apply the locked-in
  shaping defaults (``final_profit_bonus_coef`` and ``crash_reward``).

Reward shaping
--------------
- Tool-round turns: reward 0.
- Window-closing turns: clamp(0.5 + profit / starting_capital, 0, 1) (the inner
  env's reward).
- Terminal turn: ``reward += final_profit_bonus_coef * (final_cumulative_profit /
  starting_capital)`` unless the episode ended via ``bank_balance_below_zero``,
  in which case the terminal turn reward is overridden to ``crash_reward``
  (default 0.0) and the bonus is skipped.

The class is intentionally pickleable: it only stores configuration plus
references to a single in-process env instance built on first
``initial_observation`` call.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tinker
from tinker_cookbook.completers import StopCondition
from tinker_cookbook.renderers import (
    Message,
    Renderer,
    TextPart,
    ThinkingPart,
    ToolCall,
    ToolSpec,
)
from tinker_cookbook.rl.types import ActionExtra, Env, StepResult

PACKAGE_DIR = Path(__file__).resolve().parents[1]
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from infranse import (  # noqa: E402
    _build_action_history_summary,
    _extract_inline_tool_calls,
    _format_observation,
    _openai_tool_definitions,
    _parse_action,
    _sanitize_action_for_observation,
    _tool_call_arguments,
    _tool_call_id,
    _tool_call_name,
    parse_llm_action_json,
)
from infrence2 import (  # noqa: E402
    _build_task_system_prompt,
    _build_user_message,
)
from models import FashionstoreenvAction, FashionstoreenvObservation, NoteOperation  # noqa: E402
from server.fashionStoreEnv_environment import FashionstoreenvEnvironment  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_TASK = {
    "name": "fashion_store_90_day_run",
    "description": (
        "Run the fashion store profitably over 30 decision windows (90 simulated days; "
        "each window commits 3 days)."
    ),
    "max_steps": 30,
    "success_threshold": 0.5,
}


@dataclass
class FashionStoreRLEnvConfig:
    """Configuration for one rollout of :class:`FashionStoreRLEnv`."""

    episode_date: str
    seed_dir: Path
    max_windows: int = 30
    max_tool_rounds_per_window: int = 4
    max_format_retries_per_window: int = 1
    final_profit_bonus_coef: float = 0.2
    crash_reward: float = 0.0
    format_validity_bonus: float = 0.0
    task: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_TASK))


def _to_tinker_tool_spec(openai_tool: dict[str, Any]) -> ToolSpec:
    fn = openai_tool.get("function") or {}
    return ToolSpec(  # type: ignore[call-arg]
        name=str(fn.get("name", "")),
        description=str(fn.get("description", "")),
        parameters=dict(fn.get("parameters") or {}),
    )


def _extract_assistant_text(content: Any) -> str:
    """Return assistant text content for action parsing.

    Preference order, since GptOssRenderer.parse_response can hand us either a
    raw decoded string (when no stop token was seen, or when no Harmony channel
    parsed cleanly) or a structured ``list[ContentPart]`` of TextPart /
    ThinkingPart entries:

    1. ``str`` content -> returned as-is.
    2. ``list`` content with at least one TextPart (final/commentary channel) ->
       concatenated text.
    3. ``list`` content with only ThinkingPart entries (analysis-only turn) ->
       fall back to concatenated thinking. SFT-warmstarted models occasionally
       emit their JSON action (or a trailing ``assistantfinal{...}`` marker)
       inside the analysis channel; ``parse_llm_action_json`` is already robust
       to leading reasoning, so feeding it the thinking text gives us a chance
       to recover instead of submitting a forced no-op.
    """

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        for entry in content:
            if not isinstance(entry, dict):
                continue
            entry_type = entry.get("type")
            if entry_type == "text":
                text_parts.append(str(entry.get("text") or ""))
            elif entry_type == "thinking":
                thinking_parts.append(str(entry.get("thinking") or ""))
        if text_parts:
            return "".join(text_parts)
        return "".join(thinking_parts)
    return ""


def _split_text_and_thinking(content: Any) -> tuple[str, str]:
    """Return ``(text, thinking)`` split for full-fidelity parse-failure logging."""

    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    for entry in content:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("type")
        if entry_type == "text":
            text_parts.append(str(entry.get("text") or ""))
        elif entry_type == "thinking":
            thinking_parts.append(str(entry.get("thinking") or ""))
    return "".join(text_parts), "".join(thinking_parts)


def _contains_balanced_json_object(text: str) -> bool:
    """Return whether ``text`` contains at least one balanced JSON object."""

    depth = 0
    in_string = False
    escaped = False
    found_start = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
            continue
        if char == "{":
            found_start = True
            depth += 1
            continue
        if char == "}" and found_start:
            depth -= 1
            if depth == 0:
                return True
    return False


def _execute_inner_tool(
    inner_env: FashionstoreenvEnvironment,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    name = (tool_name or "").lower()
    if name == "buying_search":
        return inner_env.buying_search(
            query=str(arguments.get("query", "")),
            gender=str(arguments.get("gender", "unisex")),
            limit=int(arguments.get("limit", 10)),
        )
    if name == "social_media":
        return inner_env.social_media(
            days=int(arguments.get("days", 3)),
            mode=str(arguments.get("mode", "compact")),
        )
    if name == "edit_notes":
        operations = [
            NoteOperation(
                operation=item["operation"],
                note_id=item.get("note_id"),
                text=item.get("text"),
            )
            for item in arguments.get("operations", [])
            if isinstance(item, dict)
        ]
        return inner_env.edit_notes(operations)
    raise ValueError(f"Unknown tool call {tool_name!r}.")


def _jsonable(value: Any) -> Any:
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        return _jsonable(value.model_dump())
    if hasattr(value, "dict"):
        return _jsonable(value.dict())
    try:
        json.dumps(value)
    except TypeError:
        return str(value)
    return value


def _execute_tool_call(
    inner_env: FashionstoreenvEnvironment,
    tool_call: ToolCall,
) -> tuple[str, str]:
    """Run one tool call. Returns ``(tool_name, result_json)``."""

    tool_name = tool_call.function.name
    try:
        arguments = json.loads(tool_call.function.arguments or "{}")
        if not isinstance(arguments, dict):
            arguments = {}
    except json.JSONDecodeError as exc:
        return tool_name, json.dumps({"ok": False, "error": f"Invalid arguments JSON: {exc}"})

    try:
        result = _execute_inner_tool(inner_env, tool_name, arguments)
        return tool_name, json.dumps({"ok": True, "result": _jsonable(result)}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - surface the failure to the model
        return tool_name, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


def _to_tinker_tool_call(tool_call: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=_tool_call_id(tool_call),
        function=ToolCall.FunctionBody(
            name=_tool_call_name(tool_call),
            arguments=json.dumps(_tool_call_arguments(tool_call), ensure_ascii=False),
        ),
    )


class FashionStoreRLEnv(Env):
    """Multi-turn tool-calling Tinker env wrapping :class:`FashionstoreenvEnvironment`."""

    def __init__(
        self,
        *,
        config: FashionStoreRLEnvConfig,
        renderer: Renderer,
    ) -> None:
        self._config = config
        self._renderer = renderer
        self._task = dict(config.task)
        self._task_system_prompt = _build_task_system_prompt(self._task)

        self._inner_env: FashionstoreenvEnvironment | None = None
        self._messages: list[Message] = []
        self._tool_specs: list[ToolSpec] = []
        self._action_history: list[str] = []
        self._step_rewards: list[float] = []

        self._window_idx = 0
        self._round_idx = 0
        self._last_reward = 0.0
        self._last_obs: FashionstoreenvObservation | None = None
        self._starting_capital = 0.0
        self._starting_profit = 0.0
        self._n_tool_rounds_per_window: list[int] = []
        self._n_assistant_turns = 0
        self._n_format_failures = 0
        self._n_format_retries = 0
        self._format_retry_idx = 0
        self._crashed = False
        self._crash_reason: str | None = None

    async def initial_observation(self) -> tuple[tinker.ModelInput, StopCondition]:
        if self._inner_env is None:
            self._inner_env = FashionstoreenvEnvironment(data_dir=self._config.seed_dir)
            obs = self._inner_env.reset()
            self._tool_specs = [
                _to_tinker_tool_spec(spec) for spec in _openai_tool_definitions(obs)
            ]
            self._starting_capital = float(self._inner_env._capital(self._inner_env._runtime))
            self._starting_profit = float(
                self._inner_env._runtime["store"]["cumulative_profit_inr"]
            )
            self._last_obs = obs
            self._window_idx = 1
            self._round_idx = 0
            self._build_window_messages(obs)

        return self._build_observation()

    async def step(
        self,
        action: list[int],
        *,
        extra: ActionExtra | None = None,
    ) -> StepResult:
        if self._inner_env is None or self._last_obs is None:
            raise RuntimeError("FashionStoreRLEnv.step called before initial_observation().")

        self._n_assistant_turns += 1
        message, _stopped = self._renderer.parse_response(action)
        raw_text, raw_thinking = _split_text_and_thinking(message.get("content"))
        text_content = _extract_assistant_text(message.get("content"))
        tool_calls: list[ToolCall] = list(message.get("tool_calls") or [])
        if not tool_calls:
            valid_tool_names = [tool_spec["name"] for tool_spec in self._tool_specs]
            inline_tool_calls = _extract_inline_tool_calls(
                text_content,
                valid_tool_names=valid_tool_names,
            )
            tool_calls = [_to_tinker_tool_call(tool_call) for tool_call in inline_tool_calls]
            if tool_calls:
                text_content = ""
        unparsed = list(message.get("unparsed_tool_calls") or [])

        wants_tool = bool(tool_calls)
        rounds_remaining = self._round_idx < self._config.max_tool_rounds_per_window

        if wants_tool and rounds_remaining:
            return self._handle_tool_round(message, tool_calls, text_content)

        if wants_tool and not rounds_remaining:
            logger.info(
                "[%s] window %d: tool budget exhausted with %d rounds; forcing finalization.",
                self._config.episode_date,
                self._window_idx,
                self._round_idx,
            )

        return self._handle_final_action(
            text_content=text_content,
            unparsed=unparsed,
            raw_text=raw_text,
            raw_thinking=raw_thinking,
            tool_calls=tool_calls,
        )

    def _handle_tool_round(
        self,
        assistant_message: Message,
        tool_calls: list[ToolCall],
        text_content: str,
    ) -> StepResult:
        assistant_entry: Message = {
            "role": "assistant",
            "content": text_content,
            "tool_calls": tool_calls,
        }
        self._messages.append(assistant_entry)

        for tool_call in tool_calls:
            assert self._inner_env is not None
            tool_name, result_json = _execute_tool_call(self._inner_env, tool_call)
            self._messages.append(
                {
                    "role": "tool",
                    "name": tool_name,
                    "tool_call_id": tool_call.id or "",
                    "content": result_json,
                }
            )

        self._round_idx += 1
        observation, stop_condition = self._build_observation()
        return StepResult(
            reward=0.0,
            episode_done=False,
            next_observation=observation,
            next_stop_condition=stop_condition,
            metrics={"tool_round": float(self._round_idx)},
            logs={
                "phase": "tool_round",
                "window_idx": int(self._window_idx),
                "round_idx": int(self._round_idx),
                "n_tool_calls": int(len(tool_calls)),
            },
        )

    def _handle_final_action(
        self,
        *,
        text_content: str,
        unparsed: list[Any],
        raw_text: str = "",
        raw_thinking: str = "",
        tool_calls: list[ToolCall] | None = None,
    ) -> StepResult:
        assert self._inner_env is not None
        assert self._last_obs is not None

        self._messages.append({"role": "assistant", "content": text_content})

        raw_action: dict[str, Any] = {}
        action_obj: FashionstoreenvAction = FashionstoreenvAction()
        format_ok = False
        parse_error: str | None = None
        try:
            if not _contains_balanced_json_object(text_content):
                raise ValueError("no balanced action JSON object found")
            raw_action = parse_llm_action_json(text_content)
            action_obj = _parse_action(raw_action)
            action_obj = _sanitize_action_for_observation(action_obj, self._last_obs)
            format_ok = True
        except Exception as exc:  # noqa: BLE001 - log + fall back to no-op
            parse_error = str(exc)
            self._n_format_failures += 1
            self._log_parse_failure(
                exc=exc,
                text_content=text_content,
                raw_text=raw_text,
                raw_thinking=raw_thinking,
                tool_calls=tool_calls or [],
                unparsed=unparsed,
            )
            if self._format_retry_idx < self._config.max_format_retries_per_window:
                return self._handle_format_retry(parse_error=parse_error)

            logger.info(
                "[%s] window %d: format retry budget exhausted; submitting no-op.",
                self._config.episode_date,
                self._window_idx,
            )

        try:
            obs = self._inner_env.step(action_obj)
        except Exception as exc:  # noqa: BLE001 - inner env validation failed
            parse_error = str(exc)
            self._n_format_failures += 1
            action_obj = FashionstoreenvAction()
            try:
                obs = self._inner_env.step(action_obj)
            except Exception as retry_exc:  # noqa: BLE001 - hard failure, terminate
                logger.error(
                    "[%s] window %d: pass-step failed (%s); terminating episode.",
                    self._config.episode_date,
                    self._window_idx,
                    retry_exc,
                )
                done = True
                metadata = {"done_reason": "env_step_failure", "error": str(retry_exc)}
                step_reward = self._config.crash_reward
                self._crashed = True
                self._crash_reason = "env_step_failure"
                self._step_rewards.append(step_reward)
                self._n_tool_rounds_per_window.append(self._round_idx)
                empty_obs = self._renderer.build_generation_prompt(self._messages)
                return StepResult(
                    reward=step_reward,
                    episode_done=True,
                    next_observation=empty_obs,
                    next_stop_condition=self._renderer.get_stop_sequences(),
                    metrics=self._final_metrics(parse_error=parse_error),
                    logs={
                        "phase": "terminal",
                        "window_idx": int(self._window_idx),
                        "done_reason": "env_step_failure",
                        "parse_error": parse_error or "",
                    },
                )

        env_reward = float(obs.reward or 0.0)
        done_reason = ""
        metadata = obs.metadata or {}
        if isinstance(metadata, dict):
            done_reason = str(metadata.get("done_reason") or "")
        crashed_now = bool(obs.done) and done_reason == "bank_balance_below_zero"
        episode_done = bool(obs.done) or self._window_idx >= self._config.max_windows

        step_reward = env_reward
        if format_ok and self._config.format_validity_bonus > 0:
            step_reward += float(self._config.format_validity_bonus)

        if episode_done:
            if crashed_now:
                step_reward = float(self._config.crash_reward)
                self._crashed = True
                self._crash_reason = done_reason or "bank_balance_below_zero"
            else:
                final_profit = float(obs.store.cumulative_profit_inr) - self._starting_profit
                if self._starting_capital > 0 and self._config.final_profit_bonus_coef:
                    step_reward += (
                        float(self._config.final_profit_bonus_coef)
                        * final_profit
                        / self._starting_capital
                    )

        self._action_history.append(
            _build_action_history_summary(
                self._window_idx, raw_action, env_reward, obs
            )
        )
        self._step_rewards.append(step_reward)
        self._n_tool_rounds_per_window.append(self._round_idx)
        self._format_retry_idx = 0

        if episode_done:
            final_obs = self._renderer.build_generation_prompt(self._messages)
            return StepResult(
                reward=step_reward,
                episode_done=True,
                next_observation=final_obs,
                next_stop_condition=self._renderer.get_stop_sequences(),
                metrics=self._final_metrics(parse_error=parse_error),
                logs={
                    "phase": "terminal",
                    "window_idx": int(self._window_idx),
                    "env_reward": float(env_reward),
                    "shaped_reward": float(step_reward),
                    "done_reason": done_reason or "",
                    "parse_error": parse_error or "",
                },
            )

        self._last_obs = obs
        self._last_reward = env_reward
        self._window_idx += 1
        self._round_idx = 0
        self._build_window_messages(obs)
        observation, stop_condition = self._build_observation()
        return StepResult(
            reward=step_reward,
            episode_done=False,
            next_observation=observation,
            next_stop_condition=stop_condition,
            metrics={"window_reward": float(env_reward)},
            logs={
                "phase": "window_close",
                "window_idx": int(self._window_idx - 1),
                "env_reward": float(env_reward),
                "parse_error": parse_error or "",
            },
        )

    def _log_parse_failure(
        self,
        *,
        exc: Exception,
        text_content: str,
        raw_text: str,
        raw_thinking: str,
        tool_calls: list[ToolCall],
        unparsed: list[Any],
    ) -> None:
        """Dump the full assistant turn to the logger when JSON parsing fails.

        We surface the parsed text channel, the analysis/thinking channel, any
        tool calls the renderer extracted, and any unparsed-tool-call errors so
        the failure is debuggable from the log alone (no need to wait for the
        post-rollout pretty printer).
        """

        header = (
            f"[{self._config.episode_date}] window {self._window_idx}: "
            f"action parse failed ({exc})."
        )
        sections: list[str] = [header]
        sections.append(
            f"--- final text_content (used for parsing, len={len(text_content)}) ---\n"
            f"{text_content if text_content else '<empty>'}"
        )
        if raw_text and raw_text != text_content:
            sections.append(
                f"--- raw text channel (len={len(raw_text)}) ---\n{raw_text}"
            )
        if raw_thinking:
            sections.append(
                f"--- thinking channel (len={len(raw_thinking)}) ---\n{raw_thinking}"
            )
        if tool_calls:
            tc_lines: list[str] = []
            for tc_idx, tool_call in enumerate(tool_calls):
                fn = getattr(tool_call, "function", None)
                tc_lines.append(
                    f"  [{tc_idx}] id={getattr(tool_call, 'id', None)!r} "
                    f"name={getattr(fn, 'name', '?')!r} "
                    f"args={getattr(fn, 'arguments', '')!r}"
                )
            sections.append("--- tool_calls ---\n" + "\n".join(tc_lines))
        if unparsed:
            up_lines: list[str] = []
            for up_idx, item in enumerate(unparsed):
                up_lines.append(
                    f"  [{up_idx}] error={getattr(item, 'error', '')!r} "
                    f"raw={getattr(item, 'raw_text', '')!r}"
                )
            sections.append("--- unparsed_tool_calls ---\n" + "\n".join(up_lines))
        logger.info("\n".join(sections))

    def _handle_format_retry(self, *, parse_error: str) -> StepResult:
        """Keep the current window open and ask for corrected action JSON."""

        self._format_retry_idx += 1
        self._n_format_retries += 1
        self._messages.append(
            {
                "role": "user",
                "content": (
                    "Your previous turn was not parseable as the bundled action JSON "
                    f"({parse_error}). Do not call tools now. Reply with exactly one "
                    "valid JSON object using keys reasoning, orders, prices, "
                    "action_ids, and notes. Use empty lists when taking no action."
                ),
            }
        )
        observation, stop_condition = self._build_observation()
        return StepResult(
            reward=0.0,
            episode_done=False,
            next_observation=observation,
            next_stop_condition=stop_condition,
            metrics={
                "format_failure": 1.0,
                "format_retry": float(self._format_retry_idx),
            },
            logs={
                "phase": "format_retry",
                "window_idx": int(self._window_idx),
                "round_idx": int(self._round_idx),
                "parse_error": parse_error,
                "retry_idx": int(self._format_retry_idx),
            },
        )

    def _build_window_messages(self, obs: FashionstoreenvObservation) -> None:
        observation_text = _format_observation(obs)
        user_text = _build_user_message(
            step=self._window_idx,
            observation_text=observation_text,
            last_reward=self._last_reward,
            action_history=self._action_history,
        )
        self._messages = [
            *self._renderer.create_conversation_prefix_with_tools(
                self._tool_specs, self._task_system_prompt
            ),
            {"role": "user", "content": user_text},
        ]
        self._format_retry_idx = 0

    def _build_observation(self) -> tuple[tinker.ModelInput, StopCondition]:
        prompt = self._renderer.build_generation_prompt(self._messages)
        return prompt, self._renderer.get_stop_sequences()

    def _final_metrics(self, *, parse_error: str | None) -> dict[str, float | int]:
        n_windows = len(self._n_tool_rounds_per_window)
        return {
            "windows_completed": int(n_windows),
            "assistant_turns": int(self._n_assistant_turns),
            "format_failures": int(self._n_format_failures),
            "format_retries": int(self._n_format_retries),
            "mean_tool_rounds": (
                float(sum(self._n_tool_rounds_per_window) / n_windows) if n_windows else 0.0
            ),
            "crashed": float(1.0 if self._crashed else 0.0),
            "had_parse_error": float(1.0 if parse_error else 0.0),
        }
