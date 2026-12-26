"""回归：会话详情接口兼容不带 `<adapter>-` 前缀的裸 session_id。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agentlens import audit


def _record(conversation_id: str, *, turn: int = 0) -> dict:
    return {
        "schema_version": "0.3",
        "run_id": f"{conversation_id}-t{turn}",
        "conversation_id": conversation_id,
        "case_id": "c1",
        "adapter": "claude-code",
        "turn": turn,
        "model": "demo",
        "status": "ok",
        "answer": "好的。",
        "spans": [],
        "tokens": {"prompt": 100, "completion": 50},
        "meta": {},
    }


class ConversationDetailBareSessionIdTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.chat_dir = Path(self._tmp.name)
        self.chat_file = self.chat_dir / "chat-20261225.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, *records: dict) -> None:
        self.chat_file.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
            encoding="utf-8",
        )

    def test_full_id_and_bare_session_id_resolve_to_the_same_conversation(self) -> None:
        self._write(_record("claude-code-abc12345", turn=0), _record("claude-code-abc12345", turn=1))

        by_full = audit.conversation_detail(self.chat_dir, "claude-code-abc12345", None)
        by_bare = audit.conversation_detail(self.chat_dir, "abc12345", None)

        self.assertIsNotNone(by_full)
        self.assertIsNotNone(by_bare)
        assert by_full is not None and by_bare is not None
        self.assertEqual(len(by_full["rows"]), 2)
        self.assertEqual(by_bare["rows"], by_full["rows"])
        # 返回的是落盘的完整会话 id，而不是调用方传进来的裸 id
        self.assertEqual(by_bare["conversation_id"], "claude-code-abc12345")
        self.assertEqual(by_full["conversation_id"], "claude-code-abc12345")

    def test_exact_match_wins_over_suffix_match(self) -> None:
        self._write(_record("codex-abc12345"), _record("abc12345"))

        detail = audit.conversation_detail(self.chat_dir, "abc12345", None)

        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["conversation_id"], "abc12345")
        self.assertEqual(len(detail["rows"]), 1)

    def test_unknown_or_too_short_ids_return_none(self) -> None:
        self._write(_record("claude-code-abc12345"))

        self.assertIsNone(audit.conversation_detail(self.chat_dir, "zzzz99999", None))
        # 过短的 id 不做后缀兜底，避免把不相干的会话匹配上
        self.assertIsNone(audit.conversation_detail(self.chat_dir, "12345", None))


if __name__ == "__main__":
    unittest.main()
