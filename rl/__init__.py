"""Reinforcement-learning pipeline for the Fashion Store OpenEnv environment.

Submodules:
    - ``rl.fashion_store_env`` - Tinker ``Env`` wrapping ``FashionstoreenvEnvironment``
      with the multi-round OpenAI tool dance (mirrors ``infrence2.py``).
    - ``rl.dataset`` - ``RLDataset`` over the 19 episode seeds.
    - ``rl.sft_warmup`` - Tinker SFT (LoRA r=32) bootstrap on the JSONL traces.
    - ``rl.train_rl`` - GRPO training loop with reward shaping + crash penalty.
    - ``rl.inference_rl`` - ``infrence2``-style inference runner over all 19 episodes.
"""
