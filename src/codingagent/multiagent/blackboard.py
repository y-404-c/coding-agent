"""共享黑板：带版本号 CAS 的并发安全状态 + append-only 审计日志。

之所以不直接用 dict：三角色（Planner/Executor/Critic）在线程池里并发写，
需要防止「后写覆盖先写」；每次写入带 expected_version，不匹配就抛冲突，
调用方重试。所有消息 append-only，事后可从消息序列重建完整决策链。
"""

from __future__ import annotations

import threading
from typing import Any

from .models import RoleMessage, RoleName


class BlackboardConflict(RuntimeError):
    """版本号不匹配：说明有并发写入，调用方应重读后重试。"""


class Blackboard:
    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        self._state: dict[str, Any] = {}
        self._messages: list[RoleMessage] = []
        self._version = 0
        self._seq = 0
        self._lock = threading.RLock()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def write(
        self,
        role: RoleName,
        *,
        expected_version: int,
        **payload: Any,
    ) -> RoleMessage:
        """CAS 写入：版本不符抛 BlackboardConflict。payload 里的数据同时进状态和消息。"""
        with self._lock:
            if expected_version != self._version:
                raise BlackboardConflict(
                    f"expected version {expected_version}, current {self._version}"
                )
            self._seq += 1
            self._version += 1
            self._state.update(payload)
            message = RoleMessage(
                seq=self._seq,
                version=self._version,
                role=role,
                payload=dict(payload),
            )
            self._messages.append(message)
            return message

    def read(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._state.get(key, default)

    @property
    def messages(self) -> list[RoleMessage]:
        """返回副本，调用方改不到内部状态。"""
        with self._lock:
            return list(self._messages)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)
