"""RL dataset/builder wiring for the Fashion Store environment.

This module exposes:

- :func:`load_episode_dates` — load the 19 episode dates from
  ``data/episodes/index.json``.
- :func:`split_episode_dates` — apply the locked-in train/eval split (first 16
  for training, last 3 for held-out evaluation).
- :class:`FashionStoreEnvGroupBuilder` — yields ``group_size`` fresh
  :class:`FashionStoreRLEnv` instances pinned to the same starting episode date
  so that GRPO group-centered advantages compare like-for-like.
- :class:`FashionStoreRLDataset` — wraps a list of episode dates into RL-style
  batches of group builders (``batch_size`` builders per call).

The dataset is deterministic w.r.t. its ``shuffle_seed`` and is small enough
(16 dates) that we keep everything in memory.
"""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing-only imports keep helpers lightweight
    from tinker_cookbook.renderers import Renderer
    from tinker_cookbook.rl.types import Env, EnvGroupBuilder as _EnvGroupBuilderBase
    from tinker_cookbook.rl.types import RLDataset as _RLDatasetBase

try:
    from tinker_cookbook.rl.types import EnvGroupBuilder as _EnvGroupBuilderBase
    from tinker_cookbook.rl.types import RLDataset as _RLDatasetBase
except ModuleNotFoundError:  # pragma: no cover - allows lightweight tooling
    _EnvGroupBuilderBase = object  # type: ignore[assignment,misc]
    _RLDatasetBase = object  # type: ignore[assignment,misc]

DEFAULT_TASK_NAME = "fashion_store_90_day_run"
DEFAULT_TASK_MAX_STEPS = 30
DEFAULT_TASK = {
    "name": DEFAULT_TASK_NAME,
    "description": (
        "Run the fashion store profitably over 30 decision windows (90 simulated days; "
        "each window commits 3 days)."
    ),
    "max_steps": DEFAULT_TASK_MAX_STEPS,
    "success_threshold": 0.5,
}

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_INDEX_PATH = PACKAGE_DIR / "data" / "episodes" / "index.json"

TRAIN_EPISODE_COUNT = 16
EVAL_EPISODE_COUNT = 3


def load_episode_dates(index_path: Path | str | None = None) -> list[str]:
    """Return the ordered list of episode dates from ``index.json``."""

    path = Path(index_path) if index_path else DEFAULT_INDEX_PATH
    if not path.exists():
        raise FileNotFoundError(f"Episode index not found at {path}.")
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    episodes = payload.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        raise ValueError(f"Episode index {path} did not list any dates.")
    return [str(date) for date in episodes]


def split_episode_dates(
    dates: list[str],
    *,
    train_count: int = TRAIN_EPISODE_COUNT,
    eval_count: int = EVAL_EPISODE_COUNT,
) -> tuple[list[str], list[str]]:
    """Split into (train, eval) preserving the chronological order."""

    if len(dates) < train_count + eval_count:
        raise ValueError(
            f"Need at least {train_count + eval_count} episodes; got {len(dates)}."
        )
    return list(dates[:train_count]), list(dates[train_count : train_count + eval_count])


def episode_seed_dir(episode_date: str, *, root: Path | None = None) -> Path:
    base = (root or DEFAULT_INDEX_PATH.parent) / episode_date
    if not base.exists():
        raise FileNotFoundError(f"Missing episode seed directory {base}.")
    return base


@dataclass
class FashionStoreEnvGroupBuilder(_EnvGroupBuilderBase):  # type: ignore[misc]
    """One :class:`EnvGroupBuilder` per training-batch episode date.

    ``make_envs`` returns ``group_size`` fresh :class:`FashionStoreRLEnv`
    clones, all anchored to the same seed dir so GRPO advantages stay valid.
    """

    episode_date: str
    seed_dir: Path
    renderer: "Renderer"
    group_size: int
    max_windows: int = 30
    max_tool_rounds_per_window: int = 4
    max_format_retries_per_window: int = 1
    final_profit_bonus_coef: float = 0.2
    crash_reward: float = 0.0
    format_validity_bonus: float = 0.0
    task: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_TASK))
    tags: list[str] = field(default_factory=list)

    async def make_envs(self) -> Sequence["Env"]:
        from rl.fashion_store_env import (
            FashionStoreRLEnv,
            FashionStoreRLEnvConfig,
        )

        envs: list[Env] = []
        for _ in range(int(self.group_size)):
            config = FashionStoreRLEnvConfig(
                episode_date=self.episode_date,
                seed_dir=self.seed_dir,
                max_windows=self.max_windows,
                max_tool_rounds_per_window=self.max_tool_rounds_per_window,
                max_format_retries_per_window=self.max_format_retries_per_window,
                final_profit_bonus_coef=self.final_profit_bonus_coef,
                crash_reward=self.crash_reward,
                format_validity_bonus=self.format_validity_bonus,
                task=dict(self.task),
            )
            envs.append(FashionStoreRLEnv(config=config, renderer=self.renderer))
        return envs

    def logging_tags(self) -> list[str]:
        return [self.episode_date, *self.tags]


class FashionStoreRLDataset(_RLDatasetBase):  # type: ignore[misc]
    """RL dataset that batches over training episode dates.

    The dataset is shuffled deterministically per epoch (``set_epoch`` uses the
    seed). Each ``get_batch(index)`` call returns ``batch_size`` group builders;
    for episode counts below ``batch_size * (index + 1)`` we wrap around with a
    fresh shuffle so long-running RL trainers always have data.
    """

    def __init__(
        self,
        *,
        episode_dates: Sequence[str],
        renderer: "Renderer",
        batch_size: int = 2,
        group_size: int = 2,
        max_windows: int = 30,
        max_tool_rounds_per_window: int = 4,
        max_format_retries_per_window: int = 1,
        final_profit_bonus_coef: float = 0.2,
        crash_reward: float = 0.0,
        format_validity_bonus: float = 0.0,
        episodes_root: Path | None = None,
        shuffle_seed: int = 0,
        tags: list[str] | None = None,
    ) -> None:
        if not episode_dates:
            raise ValueError("episode_dates cannot be empty.")
        if batch_size <= 0 or group_size <= 0:
            raise ValueError("batch_size and group_size must be positive.")

        self._episode_dates = list(episode_dates)
        self._renderer = renderer
        self._batch_size = int(batch_size)
        self._group_size = int(group_size)
        self._max_windows = int(max_windows)
        self._max_tool_rounds_per_window = int(max_tool_rounds_per_window)
        self._max_format_retries_per_window = int(max_format_retries_per_window)
        self._final_profit_bonus_coef = float(final_profit_bonus_coef)
        self._crash_reward = float(crash_reward)
        self._format_validity_bonus = float(format_validity_bonus)
        self._episodes_root = episodes_root or DEFAULT_INDEX_PATH.parent
        self._shuffle_seed = int(shuffle_seed)
        self._tags = list(tags or [])

        self._order: list[str] = []
        self.set_epoch(self._shuffle_seed)

    def set_epoch(self, seed: int = 0) -> None:
        rng = random.Random(seed)
        order = list(self._episode_dates)
        rng.shuffle(order)
        self._order = order

    def _builder_for(self, episode_date: str) -> FashionStoreEnvGroupBuilder:
        return FashionStoreEnvGroupBuilder(
            episode_date=episode_date,
            seed_dir=episode_seed_dir(episode_date, root=self._episodes_root),
            renderer=self._renderer,
            group_size=self._group_size,
            max_windows=self._max_windows,
            max_tool_rounds_per_window=self._max_tool_rounds_per_window,
            max_format_retries_per_window=self._max_format_retries_per_window,
            final_profit_bonus_coef=self._final_profit_bonus_coef,
            crash_reward=self._crash_reward,
            format_validity_bonus=self._format_validity_bonus,
            tags=list(self._tags),
        )

    def get_batch(self, index: int) -> Sequence[FashionStoreEnvGroupBuilder]:
        if not self._order:
            raise RuntimeError("Dataset has no episodes; did you call set_epoch?")

        n = len(self._order)
        batch_size = self._batch_size
        start = index * batch_size
        builders: list[FashionStoreEnvGroupBuilder] = []
        for offset in range(batch_size):
            position = start + offset
            if position >= n and position % n == 0:
                self.set_epoch(self._shuffle_seed + (position // n))
            episode_date = self._order[position % n]
            builders.append(self._builder_for(episode_date))
        return builders

    def __len__(self) -> int:
        return max(1, len(self._order) // self._batch_size)


def build_eval_builders(
    *,
    episode_dates: Sequence[str],
    renderer: "Renderer",
    group_size: int = 1,
    max_windows: int = 30,
    max_tool_rounds_per_window: int = 4,
    max_format_retries_per_window: int = 1,
    final_profit_bonus_coef: float = 0.2,
    crash_reward: float = 0.0,
    format_validity_bonus: float = 0.0,
    episodes_root: Path | None = None,
    tags: list[str] | None = None,
) -> list[FashionStoreEnvGroupBuilder]:
    """Build one :class:`FashionStoreEnvGroupBuilder` per held-out episode date."""

    return [
        FashionStoreEnvGroupBuilder(
            episode_date=date,
            seed_dir=episode_seed_dir(date, root=episodes_root),
            renderer=renderer,
            group_size=group_size,
            max_windows=max_windows,
            max_tool_rounds_per_window=max_tool_rounds_per_window,
            max_format_retries_per_window=max_format_retries_per_window,
            final_profit_bonus_coef=final_profit_bonus_coef,
            crash_reward=crash_reward,
            format_validity_bonus=format_validity_bonus,
            tags=list(tags or []),
        )
        for date in episode_dates
    ]
