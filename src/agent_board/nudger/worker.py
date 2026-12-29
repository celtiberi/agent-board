"""Background outbox worker sending coalesced, signed nudge webhooks."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from agent_board.hogman_wake import is_hogman_url, parse_hogman_url
from agent_board.ids import dt_to_iso, iso_to_dt, new_ulid, utc_now, utc_now_iso
from agent_board.nudger.signing import sign_nudge
from agent_board.services import approvals as approvals_svc
from agent_board.services import timers as timers_svc
from agent_board.services.context import AppServices, system_context
from agent_board.services.delivery import normalize_auth_header
from agent_board.services.messages import post_message_in_tx
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store

logger = logging.getLogger(__name__)

_BACKOFF_SCHEDULE_S = (30, 120, 600, 1800, 3600, 7200)
_LATE_BACKOFF_S = 21600  # 6 hours
_DEAD_AFTER_S = 86400  # 24 hours
_STALE_LEASE_S = 60


def compute_retry_delay_s(attempt: int) -> int:
    """Return backoff delay in seconds for 1-based failure attempt count."""
    if attempt <= len(_BACKOFF_SCHEDULE_S):
        return _BACKOFF_SCHEDULE_S[max(0, attempt - 1)]
    return _LATE_BACKOFF_S


class NudgeWorker:
    """Processes due outbox nudges with coalescing, HMAC signing, and backoff."""

    def __init__(
        self,
        services: AppServices,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        hogman_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.services = services
        self._transport = transport
        self._hogman_transport = hogman_transport

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self.services.settings.nudge_timeout_s,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    def _build_hogman_client(self, sock_path: Path) -> httpx.AsyncClient:
        transport = (
            self._hogman_transport
            if self._hogman_transport is not None
            else httpx.AsyncHTTPTransport(uds=str(sock_path))
        )
        return httpx.AsyncClient(
            transport=transport,
            base_url="http://hogman-api",
            timeout=self.services.settings.nudge_timeout_s,
            follow_redirects=False,
        )

    async def _deliver_subscription(
        self,
        *,
        url: str,
        auth_header_enc: str | None,
        hmac_secret_enc: str,
        nudge_id: str,
        timestamp: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if is_hogman_url(url):
            return await self._deliver_hogman(url=url, payload=payload)
        return await self._deliver_http(
            url=url,
            auth_header_enc=auth_header_enc,
            hmac_secret_enc=hmac_secret_enc,
            nudge_id=nudge_id,
            timestamp=timestamp,
            payload=payload,
        )

    async def _deliver_hogman(
        self,
        *,
        url: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            pen, peer_id = parse_hogman_url(url)
        except ValueError:
            return {"ok": False, "status_code": None, "error": "Invalid hogman subscription target"}

        allowed_pens = self.services.settings.hogman_wake_allowed_pens
        if not allowed_pens or pen not in allowed_pens:
            return {
                "ok": False,
                "status_code": None,
                "error": "Hogman pen is not allowlisted for PO Box wakes",
            }

        sock_path = self.services.settings.resolved_hogman_api_sock()
        if self._hogman_transport is None:
            try:
                st = os.lstat(sock_path)
            except FileNotFoundError:
                return {
                    "ok": False,
                    "status_code": None,
                    "error": "Hogman developer API socket (api.sock) not found",
                }
            except OSError:
                return {
                    "ok": False,
                    "status_code": None,
                    "error": "Hogman developer API socket stat failed",
                }
            if not stat.S_ISSOCK(st.st_mode):
                return {
                    "ok": False,
                    "status_code": None,
                    "error": "Hogman developer API path is not a Unix socket",
                }

        req_body = {
            "peer_id": peer_id,
            "app": self.services.settings.hogman_wake_app,
            "content_type": "application/json",
            "body": payload,
        }
        raw_body = json.dumps(req_body, separators=(",", ":")).encode("utf-8")
        total_timeout = max(1.0, float(self.services.settings.nudge_timeout_s))

        try:

            async def _send_bounded() -> dict[str, Any]:
                async with self._build_hogman_client(sock_path) as client:
                    async with client.stream(
                        "POST",
                        f"/v1/pens/{pen}/messages",
                        content=raw_body,
                        headers={"Content-Type": "application/json"},
                    ) as resp:
                        chunks: list[bytes] = []
                        read_bytes = 0
                        async for chunk in resp.aiter_bytes():
                            take = chunk[: max(0, 4096 - read_bytes)]
                            if take:
                                chunks.append(take)
                                read_bytes += len(take)
                            if read_bytes >= 4096:
                                break
                        raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
                        if resp.status_code != 200:
                            return {
                                "ok": False,
                                "status_code": resp.status_code,
                                "error": f"Hogman API returned HTTP {resp.status_code}",
                            }
                        try:
                            data = json.loads(raw_resp)
                        except json.JSONDecodeError:
                            return {
                                "ok": False,
                                "status_code": 200,
                                "error": "Hogman API returned invalid JSON response",
                            }
                        if not isinstance(data, dict):
                            return {
                                "ok": False,
                                "status_code": 200,
                                "error": "Hogman API returned non-object response",
                            }
                        accepted = data.get("accepted")
                        rejected = data.get("rejected")
                        if isinstance(rejected, list) and len(rejected) > 0:
                            return {
                                "ok": False,
                                "status_code": 200,
                                "error": f"Hogman PO Box rejected delivery ({len(rejected)} recipient(s))",
                            }
                        if isinstance(accepted, list) and len(accepted) >= 1:
                            return {"ok": True, "status_code": 200, "error": None}
                        return {
                            "ok": False,
                            "status_code": 200,
                            "error": "Hogman PO Box accepted 0 recipient devices",
                        }

            return await asyncio.wait_for(_send_bounded(), timeout=total_timeout)
        except TimeoutError:
            return {"ok": False, "status_code": None, "error": "Hogman API request timed out"}
        except Exception as exc:
            return {
                "ok": False,
                "status_code": None,
                "error": f"Hogman API transport error ({type(exc).__name__})",
            }

    async def send_test_nudge(self, *, sub_id: str, board_slug: str | None = None) -> dict[str, Any]:
        conn = self.services.db.read_conn()
        sub = delivery_store.get_subscription_by_id(conn, sub_id)
        if sub is None:
            return {"ok": False, "status_code": None, "error": "Subscription not found"}

        resolved_slug = board_slug
        if not resolved_slug:
            sub_boards = [b for b in json.loads(sub["boards"]) if b and b != "*"]
            if sub_boards:
                resolved_slug = sub_boards[0]
            else:
                member_boards = boards_store.list_boards_for_principal(
                    conn,
                    principal_id=sub["principal_id"],
                    is_server_owner=bool(sub["is_server_owner"]),
                    include_archived=False,
                )
                resolved_slug = str(member_boards[0]["slug"]) if member_boards else "ops"

        now = utc_now()
        now_iso = dt_to_iso(now)
        nudge_id = new_ulid()
        payload = {
            "event": "board.activity",
            "board": resolved_slug,
            "principal": sub["principal_handle"],
            "subscription_id": sub["id"],
            "latest_seq": 1,
            "unread_for_you": 0,
            "types": ["system"],
            "mentioned": False,
            "urgent": False,
            "trigger_seqs": [],
            "trigger_threads": [],
            "reason": "test",
            "nudge_id": nudge_id,
            "sent_at": now_iso,
        }
        res = await self._deliver_subscription(
            url=sub["url"],
            auth_header_enc=sub["auth_header_enc"],
            hmac_secret_enc=sub["hmac_secret_enc"],
            nudge_id=nudge_id,
            timestamp=int(now.timestamp()),
            payload=payload,
        )
        if res["ok"]:
            with self.services.db.write_tx() as wconn:
                delivery_store.heal_subscription_delivery(
                    wconn,
                    sub_id=sub_id,
                    now_iso=now_iso,
                    force_enable=False,
                )
        return res

    async def _deliver_http(
        self,
        *,
        url: str,
        auth_header_enc: str | None,
        hmac_secret_enc: str,
        nudge_id: str,
        timestamp: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            hmac_secret = self.services.crypto.decrypt(hmac_secret_enc)
            sig = sign_nudge(hmac_secret, timestamp, raw_body)
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "X-Board-Nudge-Id": nudge_id,
                "X-Board-Timestamp": str(timestamp),
                "X-Board-Signature": sig,
            }
            if auth_header_enc:
                norm_auth = normalize_auth_header(self.services.crypto.decrypt(auth_header_enc))
                if norm_auth:
                    headers["Authorization"] = norm_auth

            total_timeout = max(1.0, float(self.services.settings.nudge_timeout_s))

            async def _send_bounded() -> dict[str, Any]:
                async with self._build_client() as client:
                    async with client.stream("POST", url, content=raw_body, headers=headers) as resp:
                        chunks: list[bytes] = []
                        read_bytes = 0
                        async for chunk in resp.aiter_bytes():
                            take = chunk[: max(0, 4096 - read_bytes)]
                            if take:
                                chunks.append(take)
                                read_bytes += len(take)
                            if read_bytes >= 4096:
                                break
                        snippet = b"".join(chunks).decode("utf-8", errors="replace")[:200]
                        if 200 <= resp.status_code < 300:
                            return {"ok": True, "status_code": resp.status_code, "error": None}
                        return {
                            "ok": False,
                            "status_code": resp.status_code,
                            "error": f"HTTP {resp.status_code}: {snippet}",
                        }

            return await asyncio.wait_for(_send_bounded(), timeout=total_timeout)
        except TimeoutError:
            return {"ok": False, "status_code": None, "error": "Webhook request timed out"}
        except Exception as exc:
            return {"ok": False, "status_code": None, "error": str(exc)[:300]}

    async def process_due_once(self, *, now: datetime | None = None) -> int:
        """Fire due follow-up timers, recover stale leases, claim due outbox rows, and send HTTP nudges."""
        current = now or utc_now()
        now_iso = dt_to_iso(current)
        stale_before_iso = dt_to_iso(current - timedelta(seconds=_STALE_LEASE_S))

        try:
            await asyncio.to_thread(timers_svc.process_due_timers, self.services, now=current)
        except Exception:
            logger.exception("Unhandled error processing due follow-up timers")

        try:
            await asyncio.to_thread(approvals_svc.expire_due_approvals, self.services, now_iso=now_iso)
        except Exception:
            logger.exception("Unhandled error expiring overdue approvals")

        with self.services.db.write_tx() as conn:
            delivery_store.recover_stale_sending_outbox(conn, stale_before_iso)
            due_rows = delivery_store.claim_due_outbox_rows(conn, now_iso=now_iso, limit=20)

        processed = 0
        for row in due_rows:
            processed += 1
            try:
                if not row["active"]:
                    with self.services.db.write_tx() as conn:
                        delivery_store.mark_outbox_suppressed(
                            conn, outbox_id=row["id"], reason="subscription_inactive"
                        )
                    continue

                rconn = self.services.db.read_conn()
                read_seq = delivery_store.get_cursor(rconn, row["principal_id"], row["board_id"])
                if read_seq >= int(row["latest_seq"]):
                    with self.services.db.write_tx() as conn:
                        delivery_store.mark_outbox_suppressed(conn, outbox_id=row["id"], reason="already_acked")
                        if int(row["failure_count"]) > 0:
                            delivery_store.heal_subscription_delivery(
                                conn,
                                sub_id=row["subscription_id"],
                                now_iso=now_iso,
                                force_enable=False,
                            )
                    continue

                raw_filter = json.loads(row["filter"]) if row["filter"] else {}
                details = delivery_store.get_nudge_unread_details(
                    rconn,
                    board_id=row["board_id"],
                    principal_id=row["principal_id"],
                    read_seq=read_seq,
                    filter_cfg=raw_filter if isinstance(raw_filter, dict) else {},
                )
                unread_count = int(details["unread_count"])
                if unread_count == 0 or not details["trigger_seqs"]:
                    reason = "zero_unread" if unread_count == 0 else "no_matching_triggers"
                    with self.services.db.write_tx() as conn:
                        delivery_store.mark_outbox_suppressed(conn, outbox_id=row["id"], reason=reason)
                    continue

                dnd_until = row["principal_dnd_until"] if "principal_dnd_until" in row.keys() else None
                if dnd_until and str(dnd_until) > now_iso and not details.get("urgent"):
                    with self.services.db.write_tx() as conn:
                        delivery_store.defer_sending_outbox_until(
                            conn, outbox_id=row["id"], defer_until_iso=str(dnd_until)
                        )
                    continue

                payload = {
                    "event": "board.activity",
                    "board": row["board_slug"],
                    "principal": row["principal_handle"],
                    "subscription_id": row["subscription_id"],
                    "latest_seq": int(row["latest_seq"]),
                    "unread_for_you": unread_count,
                    "types": details["types"],
                    "mentioned": details["mentioned"],
                    "urgent": bool(details.get("urgent", False)),
                    "trigger_seqs": details["trigger_seqs"],
                    "trigger_threads": details["trigger_threads"],
                    "reason": details["reason"],
                    "nudge_id": row["id"],
                    "sent_at": now_iso,
                }
                delivery_res = await self._deliver_subscription(
                    url=row["url"],
                    auth_header_enc=row["auth_header_enc"],
                    hmac_secret_enc=row["hmac_secret_enc"],
                    nudge_id=row["id"],
                    timestamp=int(current.timestamp()),
                    payload=payload,
                )

                if delivery_res["ok"]:
                    with self.services.db.write_tx() as conn:
                        delivery_store.mark_outbox_sent(
                            conn,
                            outbox_id=row["id"],
                            subscription_id=row["subscription_id"],
                            now_iso=utc_now_iso() if now is None else now_iso,
                        )
                else:
                    self._handle_outbox_failure(row, current, now_iso, str(delivery_res["error"] or "delivery failed"))
            except Exception as exc:
                logger.exception("Outbox row %s failed unexpectedly", row["id"])
                self._handle_outbox_failure(row, current, now_iso, f"worker error: {exc}"[:300])
        return processed

    def _handle_outbox_failure(self, row: Any, current: datetime, now_iso: str, err_msg: str) -> None:
        new_attempt = int(row["attempt"]) + 1
        age_s = (current - iso_to_dt(row["created_at"])).total_seconds()
        dead = age_s >= _DEAD_AFTER_S
        delay_s = compute_retry_delay_s(new_attempt)
        next_attempt = dt_to_iso(current + timedelta(seconds=delay_s))

        with self.services.db.write_tx() as conn:
            failures, auto_disabled = delivery_store.record_outbox_failure(
                conn,
                outbox_id=row["id"],
                subscription_id=row["subscription_id"],
                new_attempt=new_attempt,
                next_attempt_at=next_attempt,
                dead=dead,
                last_error=err_msg,
                now_iso=now_iso,
            )
            if auto_disabled:
                self._post_auto_disable_alerts(
                    conn,
                    board_slug=row["board_slug"],
                    principal_handle=row["principal_handle"],
                    sub_id=row["subscription_id"],
                    failures=failures,
                    err_msg=err_msg,
                    now_iso=now_iso,
                )

    def _post_auto_disable_alerts(
        self,
        conn: Any,
        *,
        board_slug: str,
        principal_handle: str,
        sub_id: str,
        failures: int,
        err_msg: str,
        now_iso: str,
    ) -> None:
        sys_ctx = system_context()
        alert_body = (
            f"Subscription `{sub_id}` for `@{principal_handle}` was auto-disabled "
            f"after {failures} consecutive nudge delivery failures. Last error: `{err_msg}`"
        )
        target_slugs = [board_slug]
        if board_slug != "ops":
            target_slugs.append("ops")
        for slug in target_slugs:
            board = boards_store.get_board_by_slug(conn, slug)
            if board is None or board["archived_at"] is not None:
                continue
            post_message_in_tx(
                conn,
                services=self.services,
                ctx=sys_ctx,
                board=board,
                thread_title="general",
                msg_type="system",
                body_md=alert_body,
                data={"subscription_id": sub_id, "principal": principal_handle},
                now_iso=now_iso,
            )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Background worker loop polling due outbox rows until stop_event is set."""
        interval = max(0.2, self.services.settings.nudge_poll_interval_s)
        while not stop_event.is_set():
            try:
                await self.process_due_once()
            except Exception:
                logger.exception("Unhandled error in nudge worker loop")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                pass
