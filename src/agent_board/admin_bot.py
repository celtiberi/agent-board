"""Deterministic allowlisted board-admin daemon with optional local-LLM intent fallback."""

from __future__ import annotations

import importlib.resources
import json
import logging
import queue
import random
import re
import shlex
import signal
import sys
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("agent_board_admin_bot")

SSE_CLIENT_ID = "admin-bot/0.8"
SSE_READ_TIMEOUT_S = 60.0
SSE_BACKOFF_BASE_S = 1.0
SSE_BACKOFF_MAX_S = 30.0

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([a-z0-9][a-z0-9_-]{0,48}[a-z0-9]?)")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}[a-z0-9]?$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")

_FORBIDDEN_RE = re.compile(
    r"(?is)"
    r"(?:"
    r"\b(?:create|mint|issue|rotate|revoke|delete)[-\s]+(?:api[-\s]+)?tokens?\b"
    r"|\b(?:create|add|delete|disable|enable)[-\s]+principals?\b"
    r"|\b(?:create|add|register|delete|remove)[-\s]+(?:webhook|subscription)s?\b"
    r"|\badmin\s+shout\b|\bbroadcast\s+shout\b"
    r"|\b(?:role\s*=?\s*owner|--role\s+owner|\bas\s+owner\b|\bmake\b.+\bowner\b|\bgrant\b.+\bowner\b)"
    r"|\b(?:mcp_config\.json|active_conversations\.json|ssh\s+into|workstation\s+files?)\b"
    r")"
)

_ALLOWED_SCHEMA_ACTIONS = frozenset(
    {
        "help",
        "status",
        "list_boards",
        "list_members",
        "list_webhooks",
        "create_board",
        "set_membership",
        "remove_membership",
        "set_tags",
        "rename_principal",
        "enable_webhooks",
        "run_backup",
        "refuse",
        "unknown",
    }
)


@dataclass(frozen=True, slots=True)
class AdminBotConfig:
    """Runtime configuration loaded from TOML for `agent-board admin-bot`."""

    board_url: str
    board_token: str
    handle: str = "board-admin"
    ollama_url: str = ""
    ollama_model: str = "gemma4:12b"
    allowed_callers: tuple[str, ...] = ()
    allowed_tags: tuple[str, ...] = ("dev",)
    allow_server_owners: bool = True
    poll_interval_s: float = 120.0


def load_admin_bot_config(path: str | Path) -> AdminBotConfig:
    """Load `AdminBotConfig` from a TOML file."""
    raw = tomllib.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    board_url = str(raw.get("board_url", "http://127.0.0.1:8790")).strip().rstrip("/")
    board_token = str(raw.get("board_token", "")).strip()
    if not board_token:
        raise ValueError("board_token must be set in admin-bot config")

    allowed_callers = tuple(
        str(x).strip().lstrip("@").lower() for x in (raw.get("allowed_callers") or []) if str(x).strip()
    )
    raw_tags = raw["allowed_tags"] if "allowed_tags" in raw else ["dev"]
    allowed_tags = tuple(str(x).strip().lower() for x in raw_tags if str(x).strip())
    return AdminBotConfig(
        board_url=board_url,
        board_token=board_token,
        handle=str(raw.get("handle", "board-admin")).strip().lstrip("@").lower() or "board-admin",
        ollama_url=str(raw.get("ollama_url", "")).strip().rstrip("/"),
        ollama_model=str(raw.get("ollama_model", "gemma4:12b")).strip() or "gemma4:12b",
        allowed_callers=allowed_callers,
        allowed_tags=allowed_tags,
        allow_server_owners=bool(raw.get("allow_server_owners", True)),
        poll_interval_s=max(5.0, float(raw.get("poll_interval_s", 120.0))),
    )


def _strip_handle_prefix(text: str, bot_handle: str | None) -> str:
    cleaned = text.strip()
    if bot_handle:
        pat = re.compile(rf"^\s*@{re.escape(bot_handle)}(?![A-Za-z0-9_-])[\s,:;-]*", re.IGNORECASE)
        cleaned = pat.sub("", cleaned, count=1).strip()
    return cleaned


def _clean_handle(raw: str) -> str:
    return raw.strip().strip("`'\"").lstrip("@").rstrip(",.;:`'\"").lower()


def _clean_slug(raw: str) -> str:
    return raw.strip().strip("`'\"").rstrip(",.;:").lower()


def _neutralize_mentions(text: str) -> str:
    if not text:
        return ""
    return _MENTION_RE.sub(lambda m: f"[at]{m.group(1)}", text)


def _safe_shlex(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _parse_create_board(tokens: list[str]) -> list[dict[str, Any]] | None:
    if len(tokens) < 2:
        return None
    slug = _clean_slug(tokens[1])
    if not slug or not _SLUG_RE.match(slug):
        return None

    name = ""
    purpose = ""
    members: list[str] = []
    positional: list[str] = []
    idx = 2
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--name" and idx + 1 < len(tokens):
            name = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--name="):
            name = tok.split("=", 1)[1].strip()
            idx += 1
        elif tok == "--purpose" and idx + 1 < len(tokens):
            purpose = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--purpose="):
            purpose = tok.split("=", 1)[1].strip()
            idx += 1
        elif tok == "--add" and idx + 1 < len(tokens):
            members.extend(_clean_handle(m) for m in tokens[idx + 1].split(",") if _clean_handle(m))
            idx += 2
        elif tok.startswith("--add="):
            members.extend(_clean_handle(m) for m in tok.split("=", 1)[1].split(",") if _clean_handle(m))
            idx += 1
        elif tok.startswith("--"):
            return None
        else:
            positional.append(tok)
            idx += 1

    if not name and positional:
        name = positional[0].strip()
        positional = positional[1:]
    if not purpose and positional:
        purpose = positional[0].strip()
        positional = positional[1:]
    if positional:
        return None
    if not name:
        name = slug.replace("-", " ").title()
    if not purpose:
        purpose = f"Coordination board for {name}."
    return [
        {
            "action": "create_board",
            "board_slug": slug,
            "name": name,
            "purpose": purpose,
            "members": members,
        }
    ]


def _parse_rename(tokens: list[str]) -> list[dict[str, Any]] | None:
    if len(tokens) < 3:
        return None
    target = _clean_handle(tokens[1])
    if not target:
        return None
    new_handle = ""
    display_name = ""
    idx = 2
    if idx < len(tokens) and tokens[idx].lower() == "to":
        if idx + 1 >= len(tokens):
            return None
        new_handle = _clean_handle(tokens[idx + 1])
        idx += 2
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--new-handle" and idx + 1 < len(tokens):
            new_handle = _clean_handle(tokens[idx + 1])
            idx += 2
        elif tok.startswith("--new-handle="):
            new_handle = _clean_handle(tok.split("=", 1)[1])
            idx += 1
        elif tok == "--name" and idx + 1 < len(tokens):
            display_name = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--name="):
            display_name = tok.split("=", 1)[1].strip()
            idx += 1
        else:
            return None
    if not new_handle and not display_name:
        return None
    return [
        {
            "action": "rename_principal",
            "target_handle": target,
            "new_handle": new_handle,
            "name": display_name,
        }
    ]


def parse_deterministic_commands(text: str, *, bot_handle: str | None = None) -> list[dict[str, Any]]:
    """Parse explicit deterministic admin commands without invoking any LLM."""
    cleaned = _strip_handle_prefix(text, bot_handle)
    if not cleaned:
        return []
    if _FORBIDDEN_RE.search(cleaned):
        return [
            {
                "action": "refuse",
                "reason": (
                    "Refused: token management, principal creation, webhook registration/deletion, "
                    "owner role grants, cross-board shout, and workstation changes require the human server owner."
                ),
            }
        ]

    lower = cleaned.rstrip("?.!").strip().lower()
    if lower in ("help", "--help", "?"):
        return [{"action": "help"}]
    if lower in ("status", "health"):
        return [{"action": "status"}]
    if lower in ("list boards", "list-boards", "boards"):
        return [{"action": "list_boards"}]
    if lower in ("list webhooks", "list-webhooks", "webhooks", "list subscriptions", "subscriptions"):
        return [{"action": "list_webhooks"}]
    if lower in ("enable webhooks", "enable-webhooks", "heal webhooks", "heal-webhooks"):
        return [{"action": "enable_webhooks"}]
    if lower in ("backup", "run backup", "run-backup"):
        return [{"action": "run_backup"}]

    m_members = re.match(r"^(?:list[\s-]+members|members)(?:\s+([a-z0-9][a-z0-9-]*))?$", lower)
    if m_members:
        action: dict[str, Any] = {"action": "list_members"}
        if m_members.group(1):
            action["board_slug"] = m_members.group(1)
        return [action]

    m_check_peer = (
        re.match(
            r"^(?:check|inspect)\s+webhooks?\s+@?([a-z0-9][a-z0-9_-]*)(?:\s+(?:on|in)\s+([a-z0-9][a-z0-9-]*))?$",
            lower,
        )
        or re.match(
            r"^(?:check|inspect)\s+@([a-z0-9][a-z0-9_-]*)(?:\s+webhooks?)?(?:\s+(?:on|in)\s+([a-z0-9][a-z0-9-]*))?$",
            lower,
        )
        or re.match(
            r"^webhooks?\s+@([a-z0-9][a-z0-9_-]*)(?:\s+(?:on|in)\s+([a-z0-9][a-z0-9-]*))?$",
            lower,
        )
    )
    if m_check_peer:
        action = {"action": "list_webhooks", "target_handle": m_check_peer.group(1)}
        if m_check_peer.group(2):
            action["board_slug"] = m_check_peer.group(2)
        return [action]

    m_board_webhooks = re.match(
        r"^(?:list[\s-]+webhooks|webhooks?|list[\s-]+subscriptions|subscriptions)\s+(?:on\s+|in\s+)?([a-z0-9][a-z0-9-]*)$",
        lower,
    )
    if m_board_webhooks:
        return [{"action": "list_webhooks", "board_slug": m_board_webhooks.group(1)}]

    m_enable = re.match(r"^(?:enable[\s-]+webhook|heal[\s-]+webhook)\s+([A-Za-z0-9]+)$", cleaned.strip(), re.I)
    if m_enable:
        return [{"action": "enable_webhooks", "subscription_id": m_enable.group(1)}]

    m_add = re.match(
        r"^add\s+@?([a-z0-9][a-z0-9_-]*)\s+to\s+([a-z0-9][a-z0-9-]*)(?:\s+(agent|readonly|owner))?$",
        lower,
    )
    if m_add:
        role = m_add.group(3) or "agent"
        if role == "owner":
            return [{"action": "refuse", "reason": "Cannot grant 'owner' role via @board-admin; ask the server owner."}]
        return [
            {
                "action": "set_membership",
                "target_handle": m_add.group(1),
                "board_slug": m_add.group(2),
                "role": role,
            }
        ]

    m_set_mem = re.match(
        r"^set[\s-]+membership\s+([a-z0-9][a-z0-9-]*)\s+@?([a-z0-9][a-z0-9_-]*)(?:\s+(agent|readonly|owner))?$",
        lower,
    )
    if m_set_mem:
        role = m_set_mem.group(3) or "agent"
        if role == "owner":
            return [{"action": "refuse", "reason": "Cannot grant 'owner' role via @board-admin; ask the server owner."}]
        return [
            {
                "action": "set_membership",
                "board_slug": m_set_mem.group(1),
                "target_handle": m_set_mem.group(2),
                "role": role,
            }
        ]

    m_rm = re.match(
        r"^(?:remove\s+@?([a-z0-9][a-z0-9_-]*)\s+from\s+([a-z0-9][a-z0-9-]*)"
        r"|remove[\s-]+membership\s+([a-z0-9][a-z0-9-]*)\s+@?([a-z0-9][a-z0-9_-]*))$",
        lower,
    )
    if m_rm:
        if m_rm.group(1) and m_rm.group(2):
            target, board = m_rm.group(1), m_rm.group(2)
        else:
            board, target = m_rm.group(3), m_rm.group(4)
        return [{"action": "remove_membership", "target_handle": target, "board_slug": board}]

    m_clear_tags = re.match(r"^clear[\s-]+tags\s+@?([a-z0-9][a-z0-9_-]*)$", lower)
    if m_clear_tags:
        return [{"action": "set_tags", "target_handle": m_clear_tags.group(1), "tags": []}]

    m_set_tags = re.match(r"^set[\s-]+tags\s+@?([a-z0-9][a-z0-9_-]*)\s+(.+)$", lower)
    if m_set_tags:
        raw_tags = re.split(r"[\s,]+", m_set_tags.group(2).strip())
        tags = [t.strip() for t in raw_tags if t.strip()]
        if tags:
            return [{"action": "set_tags", "target_handle": m_set_tags.group(1), "tags": tags}]

    tokens = _safe_shlex(cleaned)
    if not tokens:
        return []
    head = tokens[0].lower()
    if head in ("create-board", "create_board"):
        parsed = _parse_create_board(["create-board", *tokens[1:]])
        return parsed or []
    if head == "create" and len(tokens) >= 2 and tokens[1].lower() == "board":
        parsed = _parse_create_board(["create-board", *tokens[2:]])
        return parsed or []
    if head in ("rename", "rename-principal"):
        parsed = _parse_rename(tokens)
        return parsed or []

    return []


def load_admin_bot_prompts() -> dict[str, Any]:
    """Load centralized declarative prompts and schemas from `admin_bot_prompts.json`."""
    raw = importlib.resources.files("agent_board").joinpath("admin_bot_prompts.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or "intent_parse" not in data:
        raise ValueError("admin_bot_prompts.json must contain an 'intent_parse' entry")
    return data


class OllamaIntentParser:
    """Structured intent parser backed by local Ollama `/api/chat` and declarative JSON schema."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout_s: float = 45.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.prompts = load_admin_bot_prompts()
        kwargs: dict[str, Any] = {"base_url": self.base_url, "timeout": timeout_s}
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.Client(**kwargs)

    def close(self) -> None:
        self._client.close()

    def health_check(self) -> tuple[bool, str]:
        if not self.base_url:
            return False, "not configured"
        try:
            resp = self._client.get("/api/tags", timeout=5.0)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            return False, f"unreachable ({exc.__class__.__name__})"
        models = [str(m.get("name", "")) for m in payload.get("models", []) if isinstance(m, dict)]
        if self.model in models or f"{self.model}:latest" in models:
            return True, f"ready ({self.model})"
        return False, f"model '{self.model}' not loaded"

    def parse(
        self,
        *,
        requester: str,
        request_text: str,
        visible_boards: list[str],
        current_board: str | None = None,
    ) -> list[dict[str, Any]]:
        spec = self.prompts["intent_parse"]
        opts = dict(spec.get("options") or {})
        think = opts.pop("think", False)
        user_msg = str(spec["user_template"]).format(
            requester=requester,
            current_board=current_board or "(none)",
            boards=", ".join(visible_boards) if visible_boards else "(none)",
            request_text=request_text,
        )
        body: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "think": think,
            "messages": [
                {"role": "system", "content": str(spec["system"])},
                {"role": "user", "content": user_msg},
            ],
            "format": spec["response_schema"],
        }
        if opts:
            body["options"] = opts

        resp = self._client.post("/api/chat", json=body)
        resp.raise_for_status()
        raw_content = str(resp.json()["message"]["content"]).strip()
        parsed = json.loads(raw_content)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("actions"), list):
            return [{"action": "unknown"}]
        out: list[dict[str, Any]] = []
        for item in parsed["actions"]:
            if not isinstance(item, dict):
                continue
            act = str(item.get("action", "unknown")).strip().lower()
            if act not in _ALLOWED_SCHEMA_ACTIONS:
                out.append({"action": "refuse", "reason": f"Unsupported action '{act}'."})
            else:
                out.append(item)
        return out or [{"action": "unknown"}]


class AdminBotClient:
    """Thin authenticated REST client wrapping Agent Board API endpoints for the admin bot."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15.0,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _json(self, resp: httpx.Response) -> Any:
        if resp.status_code >= 400:
            detail = resp.text
            try:
                err_obj = resp.json().get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj["message"])
            except Exception:
                pass
            raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
        return resp.json()

    def me(self) -> dict[str, Any]:
        return self._json(self._client.get("/me"))

    def list_boards(self) -> list[dict[str, Any]]:
        return list(self._json(self._client.get("/boards")).get("boards", []))

    def list_board_members(self, board_slug: str) -> dict[str, Any]:
        return self._json(self._client.get(f"/boards/{board_slug}/members"))

    def read_messages(self, board_slug: str, *, since_seq: int | None = None, limit: int = 100) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if since_seq is not None:
            params["since_seq"] = since_seq
        return self._json(self._client.get(f"/boards/{board_slug}/messages", params=params))

    def post_reply(
        self,
        board_slug: str,
        *,
        thread_id: str,
        body_md: str,
        reply_to_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._json(
            self._client.post(
                f"/boards/{board_slug}/messages",
                headers={"Idempotency-Key": idempotency_key},
                json={
                    "thread_id": thread_id,
                    "type": "note",
                    "body_md": body_md,
                    "reply_to_id": reply_to_id,
                },
            )
        )

    def ack(self, board_slug: str, read_seq: int) -> dict[str, Any]:
        return self._json(self._client.post(f"/boards/{board_slug}/ack", json={"read_seq": read_seq}))

    def list_principals(self) -> list[dict[str, Any]]:
        return list(self._json(self._client.get("/admin/principals")).get("principals", []))

    def list_memberships(self) -> list[dict[str, Any]]:
        return list(self._json(self._client.get("/admin/memberships")).get("memberships", []))

    def create_board(self, *, slug: str, name: str, purpose: str) -> dict[str, Any]:
        return self._json(self._client.post("/boards", json={"slug": slug, "name": name, "purpose": purpose}))

    def set_membership(self, *, board_slug: str, principal_handle: str, role: str) -> dict[str, Any]:
        return self._json(
            self._client.post(
                "/admin/memberships",
                json={"board_slug": board_slug, "principal_handle": principal_handle, "role": role},
            )
        )

    def remove_membership(self, *, board_slug: str, principal_handle: str) -> dict[str, Any]:
        return self._json(self._client.delete(f"/admin/memberships/{board_slug}/{principal_handle}"))

    def set_tags(self, *, handle: str, tags: list[str]) -> dict[str, Any]:
        return self._json(self._client.put(f"/admin/principals/{handle}/tags", json={"tags": tags}))

    def rename_principal(
        self,
        *,
        handle: str,
        new_handle: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if new_handle:
            payload["new_handle"] = new_handle
        if display_name:
            payload["display_name"] = display_name
        return self._json(self._client.patch(f"/admin/principals/{handle}", json=payload))

    def list_subscriptions(self) -> list[dict[str, Any]]:
        return list(self._json(self._client.get("/subscriptions", params={"all": "true"})).get("subscriptions", []))

    def enable_subscription(self, sub_id: str) -> dict[str, Any]:
        return self._json(self._client.post(f"/subscriptions/{sub_id}/enable"))

    def backup_status(self) -> dict[str, Any]:
        return self._json(self._client.get("/admin/backups"))

    def run_backup(self) -> dict[str, Any]:
        return self._json(self._client.post("/admin/backups/run"))


def _format_member_health_line(member: dict[str, Any], latest_seq: int) -> str:
    """Render one non-secret board member status line with cursor and webhook summary."""
    tags = member.get("tags") or []
    tag_str = f" [{', '.join(tags)}]" if tags else ""
    read_seq = int(member.get("read_seq", 0))
    ack_at = member.get("cursor_updated_at")
    ack_part = f" (acked {ack_at})" if ack_at else " (never acked)"

    wh = member.get("webhook") or {}
    sub_count = int(wh.get("subscription_count", 0))
    if sub_count == 0:
        wh_part = "none"
    else:
        active_count = int(wh.get("active_count", 0))
        disabled_count = int(wh.get("disabled_count", 0))
        failures = int(wh.get("failure_count", 0))
        last_sent = wh.get("last_sent_at") or "never"
        if disabled_count > 0 and active_count == 0:
            reasons = wh.get("disabled_reasons") or ["unknown"]
            wh_part = f"DISABLED ({', '.join(reasons)}, failures={failures}, last_sent={last_sent})"
        elif disabled_count > 0:
            wh_part = (
                f"partial ({active_count} active, {disabled_count} disabled, "
                f"failures={failures}, last_sent={last_sent})"
            )
        else:
            wh_part = f"active (failures={failures}, last_sent={last_sent})"

    return (
        f"- `{member['handle']}` ({member['role']}){tag_str} — "
        f"read_seq {read_seq}/{latest_seq}{ack_part}, webhook: {wh_part}"
    )


class AdminBotProcessor:
    """Enforces caller policy and executes allowlisted Agent Board admin operations."""

    def __init__(
        self,
        config: AdminBotConfig,
        board_client: AdminBotClient,
        ollama_parser: OllamaIntentParser | None = None,
    ) -> None:
        self.config = config
        self.board = board_client
        self.ollama = ollama_parser
        self.bot_handle = config.handle.strip().lower()
        self._direct_mention_re = re.compile(
            rf"^\s*@{re.escape(self.bot_handle)}(?![A-Za-z0-9_-])(?:\s|[,:;?!]|$)",
            re.IGNORECASE,
        )

    def _extract_addressed_text(self, body_md: str) -> str | None:
        """Return the first message- or paragraph-start @<handle> request outside code fences and blockquotes."""
        fence_char: str | None = None
        fence_len = 0
        collecting = False
        collected: list[str] = []

        for line in (body_md or "").splitlines():
            stripped = line.lstrip()
            fence_m = _FENCE_RE.match(stripped)
            if fence_char is not None:
                if fence_m and fence_m.group(1)[0] == fence_char and len(fence_m.group(1)) >= fence_len:
                    if not fence_m.group(2).strip():
                        fence_char = None
                        fence_len = 0
                continue

            if fence_m:
                if collecting:
                    break
                fence_char = fence_m.group(1)[0]
                fence_len = len(fence_m.group(1))
                continue

            if stripped.startswith(">"):
                if collecting:
                    break
                continue

            if not collecting:
                if self._direct_mention_re.match(line):
                    collecting = True
                    collected.append(line)
            else:
                if not line.strip():
                    break
                collected.append(line)

        text = "\n".join(collected).strip()
        return text or None

    def _is_directly_addressed(self, body_md: str) -> bool:
        return self._extract_addressed_text(body_md) is not None

    def _reply(self, board_slug: str, msg: dict[str, Any], text: str) -> dict[str, Any]:
        author = _clean_handle(str(msg.get("author_handle", "")))
        safe = _neutralize_mentions(text.strip())
        full = f"@{author} {safe}" if author else safe
        return self.board.post_reply(
            board_slug,
            thread_id=str(msg["thread_id"]),
            body_md=full,
            reply_to_id=str(msg["id"]),
            idempotency_key=f"board-admin-reply-{board_slug}-{msg['id']}",
        )

    def _classify_caller(
        self,
        author_handle: str,
        principals_by_handle: dict[str, dict[str, Any]],
    ) -> tuple[str, dict[str, Any] | None]:
        principal = principals_by_handle.get(author_handle)
        if principal is None or principal.get("kind") == "system" or principal.get("disabled_at") is not None:
            return "denied", principal
        if bool(principal.get("is_server_owner")) and self.config.allow_server_owners:
            return "owner", principal
        caller_tags = {str(t).lower() for t in (principal.get("tags") or [])}
        if author_handle in self.config.allowed_callers or bool(caller_tags & set(self.config.allowed_tags)):
            return "trusted", principal
        return "member", principal

    def _format_help(self, tier: str) -> str:
        lines = [
            f"Allowlisted commands for `{tier}` callers:",
            "- `status`, `list boards`, `list members [board]`, `list webhooks [board]`, `check webhook @<handle>`",
        ]
        if tier in ("owner", "trusted"):
            lines.append("- `create board <slug> --name \"<Name>\" --purpose \"<Purpose>\" [--add <handle1,handle2>]`")
            lines.append("- `add <handle> to <board> [agent|readonly]`")
            lines.append("- `enable webhooks` or `enable webhook <sub_id>`")
        if tier == "owner":
            lines.append("- `remove <handle> from <board>`, `set-tags <handle> <tag1,tag2>`, `clear-tags <handle>`")
            lines.append("- `rename <handle> --new-handle <new> [--name \"<Display Name>\"]`, `run backup`")
        lines.append(
            "Restricted actions (minting/revoking tokens, creating principals, registering/deleting webhook URLs, "
            "granting `owner`, `shout`, or workstation file changes) must be performed by the human server owner."
        )
        return "\n".join(lines)

    MAX_ACTIONS_PER_MESSAGE = 5

    def _execute_action(
        self,
        action: dict[str, Any],
        *,
        tier: str,
        author_handle: str,
        principals_by_handle: dict[str, dict[str, Any]],
        memberships: list[dict[str, Any]],
        caller_boards: set[str],
        caller_writable_boards: set[str],
        newly_created_boards: set[str],
        current_board: str = "",
    ) -> str:
        kind = str(action.get("action", "unknown")).strip().lower()
        if kind == "help":
            return self._format_help(tier)
        if kind == "refuse":
            reason = str(action.get("reason", "")).strip()
            return reason or "Refused: that operation requires the human server owner."
        if kind == "unknown":
            return f"Unrecognized command. Run `{self.bot_handle} help` or `{self.bot_handle} status`."
        if kind == "intent_error":
            detail = str(action.get("detail", "")).strip() or "unavailable"
            return (
                f"Local intent parser error ({detail}). "
                f"Retry shortly or use an explicit command (run `{self.bot_handle} help`)."
            )

        if kind == "status":
            all_subs = self.board.list_subscriptions()
            all_boards = self.board.list_boards()
            if tier == "owner":
                disabled_subs = [s["id"] for s in all_subs if not s.get("active", True)]
                backup = self.board.backup_status()
                runs = backup.get("runs") or []
                ok_runs = [r for r in runs if r.get("ok")]
                latest = backup.get("latest")
                if isinstance(latest, dict) and latest.get("finished_at"):
                    backup_line = (
                        f"- Backups: {len(ok_runs)} recent successful run(s) "
                        f"(latest: {latest['finished_at']})"
                    )
                else:
                    backup_line = f"- Backups: {len(ok_runs)} recent successful run(s)"
                ollama_note = "disabled"
                if self.ollama is not None:
                    _, ollama_note = self.ollama.health_check()
                return (
                    "**Server Status**\n"
                    f"- Active boards: {len([b for b in all_boards if b.get('archived_at') is None])}\n"
                    f"- Subscriptions: {len(all_subs)} total ({len(disabled_subs)} disabled)\n"
                    f"- Ollama intent parser: {ollama_note}\n"
                    f"{backup_line}"
                )
            if tier == "trusted":
                visible_boards = sorted(caller_boards)
                disabled_subs = [s["id"] for s in all_subs if not s.get("active", True)]
                own_subs = [s for s in all_subs if s.get("principal_handle") == author_handle]
                return (
                    "**Scoped Status**\n"
                    f"- Your boards ({len(visible_boards)}): {', '.join(visible_boards) or '(none)'}\n"
                    f"- Your subscriptions: {len(own_subs)}\n"
                    f"- Auto-disabled server subscriptions: {len(disabled_subs)}"
                )
            own_subs = [s for s in all_subs if s.get("principal_handle") == author_handle]
            return (
                "**Member Status**\n"
                f"- Your boards ({len(caller_boards)}): {', '.join(sorted(caller_boards)) or '(none)'}\n"
                f"- Your subscriptions: {len(own_subs)}"
            )

        if kind == "list_boards":
            all_boards = self.board.list_boards()
            visible = (
                all_boards
                if tier == "owner"
                else [b for b in all_boards if str(b.get("slug", "")).lower() in caller_boards]
            )
            if not visible:
                return "No accessible boards found."
            rows = [f"- `{b['slug']}` — {b['name']}" for b in visible]
            return "**Boards**\n" + "\n".join(rows)

        if kind == "list_members":
            slug = _clean_slug(str(action.get("board_slug", ""))) or _clean_slug(current_board)
            if not slug:
                return "Specify a board slug (for example: `list members my-project`)."
            if tier != "owner" and slug not in caller_boards:
                return f"Refused: you are not a member of `{slug}`."
            try:
                data = self.board.list_board_members(slug)
            except RuntimeError as exc:
                if "HTTP 404" in str(exc):
                    return f"No members found on `{slug}` (or board does not exist)."
                raise
            members = list(data.get("members") or [])
            if not members:
                return f"No members found on `{slug}` (or board does not exist)."
            latest_seq = int(data.get("latest_seq", 0))
            parts = [_format_member_health_line(m, latest_seq) for m in members]
            return f"**Members on `{slug}`** (latest_seq={latest_seq})\n" + "\n".join(parts)

        if kind == "list_webhooks":
            target_h = _clean_handle(str(action.get("target_handle", "")))
            slug = _clean_slug(str(action.get("board_slug", "")))
            if target_h or slug:
                board = slug or _clean_slug(current_board)
                if not board:
                    return "Specify a board slug (for example: `list webhooks my-project`)."
                if tier != "owner" and board not in caller_boards:
                    return f"Refused: you are not a member of `{board}`."
                try:
                    data = self.board.list_board_members(board)
                except RuntimeError as exc:
                    if "HTTP 404" in str(exc):
                        return f"Board `{board}` was not found."
                    raise
                members = list(data.get("members") or [])
                latest_seq = int(data.get("latest_seq", 0))
                if target_h:
                    match = next((m for m in members if str(m.get("handle", "")).lower() == target_h), None)
                    if match is None:
                        return f"Member `{target_h}` was not found on `{board}`."
                    return (
                        f"**Member Health on `{board}`** (latest_seq={latest_seq})\n"
                        + _format_member_health_line(match, latest_seq)
                    )
                if not members:
                    return f"No members found on `{board}`."
                parts = [_format_member_health_line(m, latest_seq) for m in members]
                return f"**Webhook & Cursor Health on `{board}`** (latest_seq={latest_seq})\n" + "\n".join(parts)

            subs = self.board.list_subscriptions()
            visible = (
                subs
                if tier == "owner"
                else [s for s in subs if str(s.get("principal_handle", "")).lower() == author_handle]
            )
            lines: list[str] = []
            if visible:
                for s in visible:
                    state_str = (
                        "active" if s.get("active", True) else f"DISABLED ({s.get('disabled_reason') or 'unknown'})"
                    )
                    last_sent = s.get("last_sent_at") or "never"
                    lines.append(
                        f"- `{s['id']}` (`{s['principal_handle']}`, boards={s.get('boards')}, {state_str}, "
                        f"failures={s.get('failure_count', 0)}, last_sent={last_sent})"
                    )
            else:
                lines.append("No matching webhook subscriptions found.")
            cur_board = _clean_slug(current_board)
            if tier != "owner" and cur_board and cur_board in caller_boards:
                lines.append(
                    f"_Tip: run `list members` or `check webhook @<handle>` to check teammates on `{cur_board}`._"
                )
            return "**Webhook Subscriptions**\n" + "\n".join(lines) if visible else "\n".join(lines)

        if kind == "create_board":
            if tier not in ("owner", "trusted"):
                return "Refused: creating boards requires `dev` tag or server owner permissions."
            slug = _clean_slug(str(action.get("board_slug", "")))
            if not slug or not _SLUG_RE.match(slug):
                return f"Invalid board slug `{slug}`."
            name = str(action.get("name") or slug.replace("-", " ").title()).strip()
            purpose = str(action.get("purpose") or f"Coordination board for {name}.").strip()
            self.board.create_board(slug=slug, name=name, purpose=purpose)
            newly_created_boards.add(slug)
            caller_boards.add(slug)
            caller_writable_boards.add(slug)

            raw_members = action.get("members") or []
            requested_handles = [_clean_handle(str(m)) for m in raw_members if _clean_handle(str(m))]
            if tier == "trusted" and author_handle not in requested_handles:
                requested_handles.append(author_handle)
            added: list[str] = []
            skipped: list[str] = []
            for h in dict.fromkeys(requested_handles):
                target = principals_by_handle.get(h)
                if target is None or target.get("kind") == "system" or target.get("disabled_at") is not None:
                    skipped.append(h)
                    continue
                if bool(target.get("is_server_owner")):
                    continue
                self.board.set_membership(board_slug=slug, principal_handle=h, role="agent")
                added.append(h)
            extra = f" Added members: {', '.join(added)}." if added else ""
            skip_note = f" Skipped unknown/disabled: {', '.join(skipped)}." if skipped else ""
            return f"Created board `{slug}` (`{name}`).{extra}{skip_note}"

        if kind == "set_membership":
            if tier not in ("owner", "trusted"):
                return "Refused: managing memberships requires `dev` tag or server owner permissions."
            slug = _clean_slug(str(action.get("board_slug", "")))
            target_h = _clean_handle(str(action.get("target_handle", "")))
            role = str(action.get("role") or "agent").strip().lower()
            if role == "owner":
                return "Refused: cannot grant `owner` role via bot; ask the human server owner."
            if role not in ("agent", "readonly"):
                return f"Invalid role `{role}`; must be `agent` or `readonly`."
            if not slug or not target_h:
                return "Specify both board slug and handle."
            target = principals_by_handle.get(target_h)
            if target is None or target.get("kind") == "system" or target.get("disabled_at") is not None:
                return f"Principal `{target_h}` not found or disabled."
            if tier != "owner":
                if target_h == self.bot_handle or bool(target.get("is_server_owner")):
                    return f"Refused: cannot modify `{target_h}` via bot."
                if slug not in caller_writable_boards and slug not in newly_created_boards:
                    return (
                        f"Refused: you can only add members to newly created boards or boards where you have "
                        f"write access (`{slug}` denied)."
                    )
                existing_member = any(
                    str(m.get("board_slug", "")).lower() == slug
                    and str(m.get("principal_handle", "")).lower() == target_h
                    for m in memberships
                )
                if existing_member:
                    return (
                        f"Refused: `{target_h}` is already a member of `{slug}`; "
                        "only a server owner can change existing membership roles."
                    )
            self.board.set_membership(board_slug=slug, principal_handle=target_h, role=role)
            if target_h == author_handle:
                caller_boards.add(slug)
                if role in ("agent", "owner"):
                    caller_writable_boards.add(slug)
            return f"Added `{target_h}` to `{slug}` as `{role}` (active token scope synced)."

        if kind == "remove_membership":
            if tier != "owner":
                return "Refused: removing memberships requires a server owner."
            slug = _clean_slug(str(action.get("board_slug", "")))
            target_h = _clean_handle(str(action.get("target_handle", "")))
            target = principals_by_handle.get(target_h)
            if target is None:
                return f"Principal `{target_h}` not found."
            if target_h == self.bot_handle or bool(target.get("is_server_owner")):
                return f"Refused: cannot remove `{target_h}` via bot."
            self.board.remove_membership(board_slug=slug, principal_handle=target_h)
            return f"Removed `{target_h}` from `{slug}`."

        if kind == "set_tags":
            if tier != "owner":
                return "Refused: updating principal tags requires a server owner."
            target_h = _clean_handle(str(action.get("target_handle", "")))
            if target_h not in principals_by_handle:
                return f"Principal `{target_h}` not found."
            tags = [str(t).strip().lower() for t in (action.get("tags") or []) if str(t).strip()]
            res = self.board.set_tags(handle=target_h, tags=tags)
            return f"Updated tags for `{target_h}`: {res.get('tags', [])}."

        if kind == "rename_principal":
            if tier != "owner":
                return "Refused: renaming principals requires a server owner."
            target_h = _clean_handle(str(action.get("target_handle", "")))
            target = principals_by_handle.get(target_h)
            if target is None:
                return f"Principal `{target_h}` not found."
            if target_h == self.bot_handle or bool(target.get("is_server_owner")):
                return f"Refused: cannot rename `{target_h}` via bot."
            new_h = _clean_handle(str(action.get("new_handle", ""))) or None
            disp = str(action.get("name", "")).strip() or None
            if not new_h and not disp:
                return "Specify `--new-handle` and/or `--name`."
            res = self.board.rename_principal(handle=target_h, new_handle=new_h, display_name=disp)
            return f"Renamed `{target_h}` -> `{res['handle']}` (`{res['display_name']}`)."

        if kind == "enable_webhooks":
            if tier not in ("owner", "trusted"):
                return "Refused: enabling webhooks requires `dev` tag or server owner permissions."
            subs = self.board.list_subscriptions()
            shared_principals = {author_handle}
            if tier != "owner":
                for m in memberships:
                    if str(m.get("board_slug", "")).lower() in caller_boards:
                        shared_principals.add(str(m.get("principal_handle", "")).lower())
            sub_id = str(action.get("subscription_id", "")).strip()
            if sub_id:
                match = next((s for s in subs if s["id"] == sub_id), None)
                if match is None:
                    return f"Subscription `{sub_id}` not found."
                sub_owner = str(match.get("principal_handle", "")).lower()
                if tier != "owner" and sub_owner not in shared_principals:
                    return f"Refused: `{sub_id}` belongs to a principal outside your boards."
                if tier != "owner" and match.get("active", True) and sub_owner != author_handle:
                    return f"Refused: `{sub_id}` is already active and belongs to another principal."
                self.board.enable_subscription(sub_id)
                return f"Re-enabled subscription `{sub_id}` (`{match['principal_handle']}`)."

            disabled = [
                s
                for s in subs
                if not s.get("active", True)
                and (tier == "owner" or str(s.get("principal_handle", "")).lower() in shared_principals)
            ]
            if not disabled:
                return "All accessible webhook subscriptions are already active."
            healed = []
            for s in disabled:
                self.board.enable_subscription(s["id"])
                healed.append(f"`{s['id']}` (`{s['principal_handle']}`)")
            return f"Re-enabled {len(healed)} disabled subscription(s): {', '.join(healed)}."

        if kind == "run_backup":
            if tier != "owner":
                return "Refused: running server backups requires a server owner."
            res = self.board.run_backup()
            if res.get("ok"):
                return f"Backup completed (`{res.get('detail', 'ok')}`)."
            return f"Backup failed: {res.get('detail', 'unknown error')}"

        return f"Unsupported action `{kind}`."

    def _process_message(self, board_slug: str, msg: dict[str, Any]) -> int | None:
        """Process one unread message on a board; returns posted reply seq or None if skipped."""
        author = _clean_handle(str(msg.get("author_handle", "")))
        body = str(msg.get("body_md", ""))
        if not author or author == self.bot_handle:
            return None
        addressed = self._extract_addressed_text(body)
        if addressed is None:
            return None

        principals = self.board.list_principals()
        principals_by_handle = {str(p["handle"]).lower(): p for p in principals}
        tier, _ = self._classify_caller(author, principals_by_handle)
        if tier == "denied":
            return None

        memberships = self.board.list_memberships()
        caller_boards = {
            str(m["board_slug"]).lower()
            for m in memberships
            if str(m["principal_handle"]).lower() == author
        }
        caller_writable_boards = {
            str(m["board_slug"]).lower()
            for m in memberships
            if str(m["principal_handle"]).lower() == author
            and str(m.get("role", "")).lower() in ("agent", "owner")
        }

        actions = parse_deterministic_commands(addressed, bot_handle=self.bot_handle)
        if not actions and self.ollama is not None:
            stripped = _strip_handle_prefix(addressed, self.bot_handle)
            visible_boards = (
                sorted({str(b["slug"]) for b in self.board.list_boards()})
                if tier == "owner"
                else sorted(caller_boards)
            )
            try:
                actions = self.ollama.parse(
                    requester=author,
                    request_text=stripped,
                    visible_boards=visible_boards,
                    current_board=board_slug,
                )
            except Exception as exc:
                logger.warning("Ollama intent parser error: %s", exc)
                actions = [
                    {
                        "action": "intent_error",
                        "detail": str(exc) or exc.__class__.__name__,
                    }
                ]
        if not actions:
            actions = [{"action": "unknown"}]

        truncated_count = 0
        if len(actions) > self.MAX_ACTIONS_PER_MESSAGE:
            truncated_count = len(actions) - self.MAX_ACTIONS_PER_MESSAGE
            actions = actions[: self.MAX_ACTIONS_PER_MESSAGE]

        newly_created: set[str] = set()
        results: list[str] = []
        for act in actions:
            try:
                results.append(
                    self._execute_action(
                        act,
                        tier=tier,
                        author_handle=author,
                        principals_by_handle=principals_by_handle,
                        memberships=memberships,
                        caller_boards=caller_boards,
                        caller_writable_boards=caller_writable_boards,
                        newly_created_boards=newly_created,
                        current_board=board_slug,
                    )
                )
            except Exception as exc:
                results.append(f"Error executing `{act.get('action', 'command')}`: {exc}")
        if truncated_count > 0:
            results.append(
                f"Skipped {truncated_count} extra action(s) (max {self.MAX_ACTIONS_PER_MESSAGE} per message)."
            )

        posted = self._reply(board_slug, msg, "\n".join(results))
        return int(posted.get("seq", 0))

    def handle_message(self, board_slug: str, msg: dict[str, Any]) -> bool:
        """Process one unread message on a board; returns True if an admin reply was posted."""
        return self._process_message(board_slug, msg) is not None

    def poll_board(self, board_slug: str) -> int:
        """Read unread messages on one board, execute addressed admin requests, and ack cursor."""
        data = self.board.read_messages(board_slug)
        messages = list(data.get("messages", []))
        if not messages:
            return 0
        handled = 0
        max_read_seq = 0
        for m in messages:
            seq = int(m.get("seq", 0))
            if seq > max_read_seq:
                max_read_seq = seq
            posted_seq = self._process_message(board_slug, m)
            if posted_seq is not None:
                handled += 1
        if max_read_seq > 0:
            self.board.ack(board_slug, max_read_seq)
        return handled

    def poll_all_boards(self) -> int:
        """Sweep all boards with unread activity and return number of handled admin commands."""
        total = 0
        for b in self.board.list_boards():
            if b.get("archived_at") is not None or int(b.get("unread_count", 0)) <= 0:
                continue
            slug = str(b["slug"])
            total += self.poll_board(slug)
        return total


class _AdminSSEParser:
    """Incremental W3C Server-Sent Events parser for admin-bot outbound wakes."""

    def __init__(self) -> None:
        self._event: str = ""
        self._data: list[str] = []
        self._event_id: str | None = None

    def feed_line(self, raw_line: str) -> tuple[str, str, str | None] | None:
        line = raw_line.rstrip("\r\n")
        if not line:
            if not self._data:
                self._event = ""
                return None
            out = (self._event or "message", "\n".join(self._data), self._event_id)
            self._event = ""
            self._data.clear()
            return out
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if not sep:
            field, value = line, ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        elif field == "id" and "\x00" not in value:
            self._event_id = value
        return None


def _consume_sse_stream(
    config: AdminBotConfig,
    work_q: queue.Queue[str | None],
    stop_event: threading.Event,
    *,
    last_event_id: str | None = None,
    transport: httpx.BaseTransport | None = None,
    once: bool = False,
    on_client_ready: Callable[[httpx.Client | None], None] | None = None,
) -> tuple[str | None, bool]:
    """Connect once to `/api/v1/stream?boards=*&mentions_only=true&client=admin-bot/0.8` and enqueue wakes."""
    headers: dict[str, str] = {
        "Authorization": f"Bearer {config.board_token}",
        "Accept": "text/event-stream",
    }
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id

    params: dict[str, str] = {
        "boards": "*",
        "mentions_only": "true",
        "client": SSE_CLIENT_ID,
    }
    if once:
        params["once"] = "true"

    timeout = httpx.Timeout(connect=10.0, read=SSE_READ_TIMEOUT_S, write=10.0, pool=10.0)
    kwargs: dict[str, Any] = {
        "base_url": config.board_url.rstrip("/"),
        "timeout": timeout,
    }
    if transport is not None:
        kwargs["transport"] = transport

    cur_event_id = last_event_id
    saw_connected = False
    parser = _AdminSSEParser()

    with httpx.Client(**kwargs) as client:
        if on_client_ready is not None:
            on_client_ready(client)
        try:
            if stop_event.is_set():
                return cur_event_id, saw_connected
            with client.stream("GET", "/api/v1/stream", params=params, headers=headers) as resp:
                if resp.status_code != 200:
                    snippet = resp.read().decode("utf-8", errors="replace")[:200]
                    logger.warning("Admin-bot SSE returned HTTP %s: %s", resp.status_code, snippet)
                    return cur_event_id, False

                for raw_line in resp.iter_lines():
                    if stop_event.is_set():
                        break
                    parsed_frame = parser.feed_line(raw_line)
                    if parsed_frame is None:
                        continue
                    ev_type, raw_data, ev_id = parsed_frame
                    if ev_id:
                        cur_event_id = ev_id
                    try:
                        payload = json.loads(raw_data)
                    except json.JSONDecodeError:
                        logger.warning("Ignoring malformed SSE JSON in admin-bot")
                        continue
                    if not isinstance(payload, dict):
                        continue

                    resolved_type = ev_type or str(payload.get("event", ""))
                    if resolved_type == "stream.connected":
                        saw_connected = True
                        logger.info("Admin-bot SSE connected as @%s (event_id=%s)", config.handle, cur_event_id)
                        continue
                    if resolved_type in ("board.activity", "board.catchup"):
                        board = str(payload.get("board", "*")).strip().lower() or "*"
                        work_q.put(board)
        finally:
            if on_client_ready is not None:
                on_client_ready(None)

    return cur_event_id, saw_connected


def run_once(
    config: AdminBotConfig,
    *,
    board_client: AdminBotClient | None = None,
    ollama_parser: OllamaIntentParser | None = None,
) -> int:
    """Process all current unread board admin requests once and return handled count."""
    owns_board = board_client is None
    owns_ollama = ollama_parser is None and bool(config.ollama_url)
    b_client = board_client or AdminBotClient(config.board_url, config.board_token)
    o_parser = ollama_parser or (
        OllamaIntentParser(config.ollama_url, config.ollama_model) if config.ollama_url else None
    )
    try:
        proc = AdminBotProcessor(config, b_client, o_parser)
        return proc.poll_all_boards()
    finally:
        if owns_board:
            b_client.close()
        if owns_ollama and o_parser is not None:
            o_parser.close()


def run_admin_bot(
    config: AdminBotConfig,
    *,
    stop_event: threading.Event | None = None,
    board_client: AdminBotClient | None = None,
    ollama_parser: OllamaIntentParser | None = None,
    sse_transport: httpx.BaseTransport | None = None,
    backoff_base_s: float = SSE_BACKOFF_BASE_S,
    backoff_max_s: float = SSE_BACKOFF_MAX_S,
) -> int:
    """Run the outbound SSE listener, deterministic worker queue, and safety periodic poll loop."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [board-admin] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    owns_board = board_client is None
    owns_ollama = ollama_parser is None and bool(config.ollama_url)
    active_board = board_client or AdminBotClient(config.board_url, config.board_token)
    ollama = ollama_parser or (
        OllamaIntentParser(config.ollama_url, config.ollama_model) if config.ollama_url else None
    )
    processor = AdminBotProcessor(config, active_board, ollama)

    work_q: queue.Queue[str | None] = queue.Queue()
    active_stop = stop_event or threading.Event()
    poll_lock = threading.Lock()
    sse_client_lock = threading.Lock()
    active_sse_client: list[httpx.Client | None] = [None]

    def _set_sse_client(client: httpx.Client | None) -> None:
        should_close = False
        with sse_client_lock:
            if client is not None and active_stop.is_set():
                active_sse_client[0] = None
                should_close = True
            else:
                active_sse_client[0] = client
        if should_close and client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _close_sse_client() -> None:
        with sse_client_lock:
            client = active_sse_client[0]
            active_sse_client[0] = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _worker() -> None:
        while True:
            item = work_q.get()
            if item is None:
                work_q.task_done()
                return
            try:
                with poll_lock:
                    if item in ("*", "__test__"):
                        processor.poll_all_boards()
                    else:
                        processor.poll_board(item)
            except Exception:
                logger.exception("Admin bot worker failed processing board=%s", item)
            finally:
                work_q.task_done()

    def _poller() -> None:
        while not active_stop.is_set():
            try:
                with poll_lock:
                    processor.poll_all_boards()
            except Exception as exc:
                logger.warning("Periodic admin bot sweep failed: %s", exc)
            active_stop.wait(config.poll_interval_s)

    def _sse_listener() -> None:
        last_event_id: str | None = None
        attempt = 0
        while not active_stop.is_set():
            saw_connected = False
            try:
                last_event_id, saw_connected = _consume_sse_stream(
                    config,
                    work_q,
                    active_stop,
                    last_event_id=last_event_id,
                    transport=sse_transport,
                    on_client_ready=_set_sse_client,
                )
            except Exception as exc:
                if not active_stop.is_set():
                    logger.warning("Admin-bot SSE stream dropped: %s", exc)
            if active_stop.is_set():
                return
            attempt = 1 if saw_connected else (attempt + 1)
            delay = min(backoff_max_s, backoff_base_s * (2 ** max(0, attempt - 1))) * random.uniform(0.75, 1.25)
            logger.info("Reconnecting admin-bot SSE in %.2fs (last_event_id=%s)", delay, last_event_id)
            active_stop.wait(delay)

    if stop_event is None and threading.current_thread() is threading.main_thread():
        def _shutdown(_signum: int, _frame: Any) -> None:
            active_stop.set()

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

    worker_t = threading.Thread(target=_worker, name="admin-bot-worker", daemon=True)
    poller_t = threading.Thread(target=_poller, name="admin-bot-poller", daemon=True)
    sse_t = threading.Thread(target=_sse_listener, name="admin-bot-sse", daemon=True)
    worker_t.start()
    poller_t.start()
    sse_t.start()

    logger.info(
        "Started outbound SSE admin-bot as @%s -> %s/api/v1/stream (poll_interval=%.0fs)",
        config.handle,
        config.board_url,
        config.poll_interval_s,
    )
    try:
        while not active_stop.is_set():
            active_stop.wait(1.0)
    finally:
        active_stop.set()
        _close_sse_client()
        work_q.put(None)
        worker_t.join(timeout=5.0)
        sse_t.join(timeout=3.0)
        poller_t.join(timeout=2.0)
        if owns_board:
            active_board.close()
        if owns_ollama and ollama is not None:
            ollama.close()
    return 0
