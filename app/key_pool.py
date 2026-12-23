"""上游 API Key 轮询池：多 Key 轮转 + 失败冷却。

- 单 Key 时行为与旧版完全一致（始终返回该 Key，冷却不影响选择）。
- 多 Key 时按轮询分配；遇到 401/403/429 的 Key 进入冷却，期间优先使用其他 Key。
- 所有 Key 都在冷却时，返回最早解除冷却的那个，保证请求不会因无 Key 可用而直接失败。
"""

from __future__ import annotations

from time import monotonic

AUTH_FAILURE_STATUS_CODES = frozenset({401, 403})
RATE_LIMIT_STATUS_CODES = frozenset({429})
COOLDOWN_STATUS_CODES = AUTH_FAILURE_STATUS_CODES | RATE_LIMIT_STATUS_CODES


def mask_key(key: str) -> str:
    if len(key) <= 12:
        return "***"
    return f"{key[:7]}...{key[-4:]}"


class KeyPool:
    def __init__(self, keys: tuple[str, ...], cooldown_seconds: float = 60.0, clock=monotonic):
        if not keys:
            raise ValueError("KeyPool requires at least one API key")
        self._keys = tuple(keys)
        self._cooldown_seconds = max(0.0, cooldown_seconds)
        self._clock = clock
        self._cursor = 0
        self._cooldown_until: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._uses: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._keys)

    @property
    def keys(self) -> tuple[str, ...]:
        return self._keys

    def acquire(self, exclude: frozenset[str] | set[str] = frozenset()) -> str:
        """返回下一个可用 Key；exclude 用于同一请求重试时避开刚失败的 Key。"""
        now = self._clock()
        count = len(self._keys)
        for offset in range(count):
            key = self._keys[(self._cursor + offset) % count]
            if key in exclude and count > 1:
                continue
            if self._cooldown_until.get(key, 0.0) <= now:
                self._cursor = (self._cursor + offset + 1) % count
                self._uses[key] = self._uses.get(key, 0) + 1
                return key
        candidates = [k for k in self._keys if k not in exclude] or list(self._keys)
        key = min(candidates, key=lambda k: self._cooldown_until.get(k, 0.0))
        self._uses[key] = self._uses.get(key, 0) + 1
        return key

    def report(self, key: str, status_code: int, retry_after: float | None = None):
        if status_code not in COOLDOWN_STATUS_CODES:
            if 200 <= status_code < 300:
                self._failures.pop(key, None)
            return
        self._failures[key] = self._failures.get(key, 0) + 1
        if status_code in AUTH_FAILURE_STATUS_CODES:
            # 认证失败多半是 Key 失效，冷却更久
            cooldown = self._cooldown_seconds * 5
        else:
            cooldown = retry_after if retry_after is not None else self._cooldown_seconds
        self._cooldown_until[key] = self._clock() + max(0.0, cooldown)

    def snapshot(self) -> list[dict]:
        now = self._clock()
        return [
            {
                "key": mask_key(key),
                "uses": self._uses.get(key, 0),
                "failures": self._failures.get(key, 0),
                "cooldown_remaining_seconds": round(
                    max(0.0, self._cooldown_until.get(key, 0.0) - now), 1
                ),
            }
            for key in self._keys
        ]
