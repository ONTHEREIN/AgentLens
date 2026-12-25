"""敏感内容自动脱敏管线与隔离原文存储（纯标准库，零新增依赖）。

- `redact_text(text, extra_keywords=None)`：对 API Key、Bearer Token、私钥块、
  身份证号、手机号、长学号及命中的敏感关键词进行掩码脱敏，防止二次泄露；
- `RawPayloadStore(raw_dir)`：将命中敏感策略的原文隔离写入 `.local/alert_raw/<alert_id>.json`，
  强制目录 `0o700` 与文件 `0o600` 权限，并预留可选 `encrypt_fn` / `decrypt_fn` 加密钩子。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..paths import safe_chmod

_SAFE_ALERT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# 按优先级从高到低依次脱敏（先长结构/多行块，再凭证，再数字类 PII）
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{8,}=*",
)
_API_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI / Anthropic / 通用 sk-* 密钥
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b"),
    # GitHub Personal / OAuth / Fine-grained Token
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    # AWS Access Key ID
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Google API Key
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    # Slack Token
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
)
# 中国大陆 18 位身份证号
_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
# 中国大陆 11 位手机号
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 长学号 / 工号（10~16 位连续数字，位于身份证与手机号之后执行）
_LONG_NUMERIC_ID_RE = re.compile(r"(?<!\d)\d{10,16}(?!\d)")


def redact_text(text: str, extra_keywords: Sequence[str] | None = None) -> str:
    """对输入文本中的高危凭据、个人隐私信息及命中的敏感关键词进行掩码脱敏。"""
    if not text:
        return ""
    result = str(text)

    # 1. 私钥块
    result = _PRIVATE_KEY_RE.sub("[REDACTED:PRIVATE_KEY]", result)

    # 2. Bearer Token
    result = _BEARER_TOKEN_RE.sub("Bearer [REDACTED:TOKEN]", result)

    # 3. 常见 API Key
    for pattern in _API_KEY_PATTERNS:
        result = pattern.sub("[REDACTED:API_KEY]", result)

    # 4. 身份证号、手机号、长学号
    result = _ID_CARD_RE.sub("[REDACTED:ID_CARD]", result)
    result = _PHONE_RE.sub("[REDACTED:PHONE]", result)
    result = _LONG_NUMERIC_ID_RE.sub("[REDACTED:STUDENT_ID]", result)

    # 5. 命中的自定义敏感关键词（按长度降序，避免短词截断长词）
    if extra_keywords:
        cleaned = sorted(
            {str(kw).strip() for kw in extra_keywords if str(kw or "").strip()},
            key=len,
            reverse=True,
        )
        for kw in cleaned:
            result = re.sub(re.escape(kw), "[REDACTED:KEYWORD]", result, flags=re.IGNORECASE)

    return result


def redact_payload(obj: Any, extra_keywords: Sequence[str] | None = None) -> Any:
    """递归脱敏嵌套 dict/list/str 结构，便于生成安全的脱敏视图。"""
    if isinstance(obj, str):
        return redact_text(obj, extra_keywords=extra_keywords)
    if isinstance(obj, dict):
        return {k: redact_payload(v, extra_keywords=extra_keywords) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_payload(v, extra_keywords=extra_keywords) for v in obj]
    if isinstance(obj, tuple):
        return tuple(redact_payload(v, extra_keywords=extra_keywords) for v in obj)
    return obj


class RawPayloadStore:
    """敏感告警原文隔离存储（目录 0o700，文件 0o600，预留可选加解密钩子）。"""

    def __init__(
        self,
        raw_dir: Path | str,
        *,
        encrypt_fn: Callable[[bytes], bytes] | None = None,
        decrypt_fn: Callable[[bytes], bytes] | None = None,
    ) -> None:
        self.raw_dir = Path(raw_dir).expanduser().resolve()
        self._encrypt_fn = encrypt_fn
        self._decrypt_fn = decrypt_fn

    def _ensure_dir(self) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        safe_chmod(self.raw_dir, 0o700)

    def _validate_alert_id(self, alert_id: str) -> str:
        cleaned = str(alert_id or "").strip()
        if not cleaned or not _SAFE_ALERT_ID_RE.match(cleaned) or cleaned in (".", ".."):
            raise ValueError(f"非法 alert_id：{alert_id!r}")
        return cleaned

    def _resolve_ref(self, raw_ref: str) -> Path:
        ref = str(raw_ref or "").strip()
        if not ref:
            raise ValueError("raw_ref 不能为空")
        candidate = (self.raw_dir / ref).resolve() if not Path(ref).is_absolute() else Path(ref).resolve()
        try:
            candidate.relative_to(self.raw_dir)
        except ValueError as exc:
            raise ValueError(f"raw_ref 越出隔离目录：{raw_ref!r}") from exc
        return candidate

    def save_raw(self, alert_id: str, payload: dict[str, Any]) -> str:
        """将敏感原文写入 `<raw_dir>/<alert_id>.json`（权限 0o600），返回 `raw_ref`。"""
        safe_id = self._validate_alert_id(alert_id)
        self._ensure_dir()
        filename = f"{safe_id}.json"
        target = self.raw_dir / filename

        raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        if self._encrypt_fn is not None:
            raw_bytes = self._encrypt_fn(raw_bytes)

        if os.name != "nt":
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            fd = os.open(str(target), flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(raw_bytes)
            except BaseException:
                raise
            safe_chmod(target, 0o600)
        else:
            target.write_bytes(raw_bytes)

        return filename

    def load_raw(self, raw_ref: str) -> dict[str, Any]:
        """根据 `raw_ref` 读取并返回敏感原文 dict。"""
        target = self._resolve_ref(raw_ref)
        if not target.is_file():
            raise FileNotFoundError(f"隔离原文不存在：{raw_ref}")
        data = target.read_bytes()
        if self._decrypt_fn is not None:
            data = self._decrypt_fn(data)
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("隔离原文格式非法，期望 JSON 对象")
        return parsed
