"""Business services.

State machine per gap:

* absent        -- never cut, no pending cut order;
* ``pending_report`` -- released by a cut order that has not been settled yet;
* ``cut``       -- released and settled as cut.

Rules enforced here (all inside one write transaction):

1. A scan range must not cross any ``cut`` or ``pending_report`` gap.
2. A cut order is only accepted when, counting this release and all pending
   reports as already cut, a compliant final cut (3--6 frames per piece, using
   only whitelisted gaps) still exists.
3. A cut order may contain only free gaps.  A gap can be released at most once
   while a report is pending and a ``cut`` gap cannot be released again.
4. The first valid report wins: ``cut`` turns the gap to ``cut``; ``untouched``
   returns the gap to free so it may be released again.  The order always
   leaves ``pending_report``.  An identical retry replays the result, a
   contradicting report is refused.
5. A cut may not split a scan range whose ticket has not been closed yet.
6. Refusals are audited with their reason; the rejected request's state changes
   are rolled back, so the original records stay intact.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from dataclasses import dataclass, field

from .db import dump_gaps, load_gaps, utc_now
from .domain import (
    DomainError,
    completion_plan,
    crossed_gaps,
    validate_roll_gaps,
)


@dataclass
class RollView:
    id: str
    frame_count: int
    allowed_gaps: list[int]
    created_at: str
    gaps: dict[int, dict] = field(default_factory=dict)

    def state_of(self, gap: int) -> str | None:
        record = self.gaps.get(gap)
        return record["state"] if record else None

    def cut_gaps(self) -> list[int]:
        return sorted(gaps for gaps, record in self.gaps.items() if record["state"] == "cut")

    def unreported_gaps(self) -> list[int]:
        return sorted(
            gaps for gaps, record in self.gaps.items() if record["state"] == "pending_report"
        )

    def pending_cut_order_ids(self) -> list[str]:
        return sorted(
            {record["cut_order_id"] for record in self.gaps.values() if record["state"] == "pending_report"}
        )

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "frame_count": self.frame_count,
            "allowed_gaps": self.allowed_gaps,
            "created_at": self.created_at,
            "gaps": {str(gap): dict(record) for gap, record in sorted(self.gaps.items())},
        }


def _rows_to_roll(row: sqlite3.Row, gap_rows: list[sqlite3.Row]) -> RollView:
    return RollView(
        id=row["id"],
        frame_count=row["frame_count"],
        allowed_gaps=load_gaps(row["allowed_gaps"]),
        created_at=row["created_at"],
        gaps={
            gap_row["gap"]: {
                "state": gap_row["state"],
                "cut_order_id": gap_row["cut_order_id"],
                "updated_at": gap_row["updated_at"],
            }
            for gap_row in gap_rows
        },
    )


class ArchiveService:
    def __init__(self, database) -> None:
        self.db = database

    # -- audit -----------------------------------------------------------

    def audit_rejection(self, kind: str, ref: str | None, payload, error: DomainError) -> None:
        """Persist the refused request verbatim, after the main transaction rolled back.

        The audit write uses its own immediate transaction, so a rejected attempt
        can never change roll / gap / scan state, but the reason is still kept.
        """
        if hasattr(payload, "model_dump"):
            payload_value = payload.model_dump()
        else:
            payload_value = payload
        try:
            serialised = json.dumps(payload_value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            serialised = repr(payload_value)
        try:
            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO attempts (kind, ref, payload, accepted, reason_code, reason, created_at)
                    VALUES (?, ?, ?, 0, ?, ?, ?)
                    """,
                    (kind, ref, serialised, error.code, error.detail, utc_now()),
                )
        except sqlite3.Error:
            # Audit must never mask the original business rejection.
            pass

    # -- helpers ---------------------------------------------------------

    def _load_roll(self, conn: sqlite3.Connection, roll_id: str) -> RollView:
        row = conn.execute("SELECT * FROM rolls WHERE id = ?", (roll_id,)).fetchone()
        if row is None:
            raise DomainError(404, f"底片卷 {roll_id} 不存在", "roll_not_found")
        gap_rows = conn.execute(
            "SELECT gap, state, cut_order_id, updated_at FROM gap_state WHERE roll_id = ?",
            (roll_id,),
        ).fetchall()
        return _rows_to_roll(row, gap_rows)

    def _set_gap(
        self, conn: sqlite3.Connection, roll_id: str, gap: int, state: str, cut_order_id: str | None
    ) -> None:
        if state == "cut":
            conn.execute(
                """
                INSERT INTO gap_state (roll_id, gap, state, cut_order_id, updated_at)
                VALUES (?, ?, 'cut', NULL, ?)
                ON CONFLICT(roll_id, gap) DO UPDATE SET
                    state = 'cut', cut_order_id = NULL, updated_at = excluded.updated_at
                """,
                (roll_id, gap, utc_now()),
            )
        else:
            conn.execute(
                """
                INSERT INTO gap_state (roll_id, gap, state, cut_order_id, updated_at)
                VALUES (?, ?, 'pending_report', ?, ?)
                ON CONFLICT(roll_id, gap) DO UPDATE SET
                    state = 'pending_report',
                    cut_order_id = excluded.cut_order_id,
                    updated_at = excluded.updated_at
                """,
                (roll_id, gap, cut_order_id, utc_now()),
            )

    def _clear_gap(self, conn: sqlite3.Connection, roll_id: str, gap: int) -> None:
        conn.execute("DELETE FROM gap_state WHERE roll_id = ? AND gap = ?", (roll_id, gap))

    # -- commands --------------------------------------------------------

    def create_roll(self, payload) -> RollView:
        roll_id = payload.id.strip()
        if not roll_id:
            raise DomainError(400, "剪单编号不能为空", "invalid_roll_id")
        allowed_gaps = validate_roll_gaps(payload.frame_count, payload.allowed_gaps)
        with self.db.write_transaction() as conn:
            if conn.execute("SELECT 1 FROM rolls WHERE id = ?", (roll_id,)).fetchone():
                raise DomainError(409, f"剪单编号 {roll_id} 已存在", "roll_already_exists")
            conn.execute(
                "INSERT INTO rolls (id, frame_count, allowed_gaps, created_at) VALUES (?, ?, ?, ?)",
                (roll_id, payload.frame_count, dump_gaps(allowed_gaps), utc_now()),
            )
            roll = self._load_roll(conn, roll_id)
        return roll

    def get_roll(self, roll_id: str) -> RollView:
        with self.db.read_connection() as conn:
            return self._load_roll(conn, roll_id)

    def release_and_create_cut_orders(self, roll_id: str, requests) -> list[dict]:
        """Release gaps and records one cut order per request, atomically.

        ``requests`` is a list of ``{id, gaps}``.  Each request becomes a
        pending-report cut order.  All requests in the batch are validated
        against the same snapshot: the release and the pending reports all
        count as cut, and the final plan must stay feasible.
        """
        if not requests:
            raise DomainError(400, "至少需要一条剪单", "empty_cut_order_request")
        request_ids = [request.id.strip() for request in requests]
        for request_id in request_ids:
            if not request_id:
                raise DomainError(400, "剪单编号不能为空", "invalid_cut_order_id")
        if len(request_ids) != len(set(request_ids)):
            raise DomainError(400, "同一批剪单编号不能重复", "duplicate_cut_order_id")

        with self.db.write_transaction() as conn:
            roll = self._load_roll(conn, roll_id)

            # A retried request (same id, same gaps, still pending) is replayed
            # rather than re-applied, so at-most-one pending order per gap holds.
            replays: dict[str, dict] = {}
            fresh_requests = []
            for request, request_id in zip(requests, request_ids):
                existing = conn.execute(
                    "SELECT * FROM cut_orders WHERE id = ?", (request_id,)
                ).fetchone()
                if existing:
                    if (
                        existing["roll_id"] == roll_id
                        and load_gaps(existing["gaps"]) == sorted(request.gaps)
                        and existing["status"] == "pending_report"
                    ):
                        replay = self._order_dict(existing)
                        replay["idempotent_replay"] = True
                        replays[request_id] = replay
                        continue
                    raise DomainError(
                        409,
                        f"剪单编号 {request_id} 已存在（底片卷 {existing['roll_id']}），请换新编号",
                        "cut_order_exists",
                    )
                fresh_requests.append((request, request_id))

            pending_scans = conn.execute(
                "SELECT id, start_frame, end_frame FROM scans WHERE roll_id = ? AND status = 'pending'",
                (roll_id,),
            ).fetchall()
            claimed_in_batch: dict[int, str] = {}
            for request, _ in fresh_requests:
                if not request.gaps:
                    raise DomainError(400, f"剪单 {request.id} 没有给出任何格缝", "empty_cut_gaps")
                if len(request.gaps) != len(set(request.gaps)):
                    raise DomainError(400, f"剪单 {request.id} 的格缝重复", "duplicate_cut_gaps")
                for gap in request.gaps:
                    if gap in claimed_in_batch:
                        raise DomainError(
                            409,
                            f"格缝 {gap} 在同一批剪单中重复领取"
                            f"（已由 {claimed_in_batch[gap]} 领取），退回",
                            "gap_claimed_twice_in_batch",
                        )
                    if gap not in roll.allowed_gaps:
                        raise DomainError(
                            400,
                            f"格缝 {gap} 不在允许下剪的格缝清单内",
                            "gap_not_allowed",
                        )
                    state = roll.state_of(gap)
                    if state == "cut":
                        raise DomainError(409, f"格缝 {gap} 已剪，不能再次领剪", "gap_already_cut")
                    if state == "pending_report":
                        raise DomainError(
                            409,
                            f"格缝 {gap} 已有待回报的剪单 {roll.gaps[gap]['cut_order_id']}，不能重复领剪",
                            "gap_pending_report",
                        )
                    for scan in pending_scans:
                        if scan["start_frame"] <= gap < scan["end_frame"]:
                            raise DomainError(
                                409,
                                f"剪口 {gap} 切开尚未销单的扫描片段 {scan['id']}"
                                f"（{scan['start_frame']}–{scan['end_frame']} 格），退回",
                                "cut_splits_pending_scan",
                            )
                    claimed_in_batch[gap] = request.id

            fresh_gaps = [gap for request, _ in fresh_requests for gap in request.gaps]
            mandatory = set(roll.cut_gaps()) | set(roll.unreported_gaps()) | set(fresh_gaps)
            plan = completion_plan(roll.frame_count, roll.allowed_gaps, mandatory)
            if plan is None:
                raise DomainError(
                    409,
                    "按本次要发的剪口和待回报的剪口计算，已无合规剪法（每段须 3–6 格），退回",
                    "future_cut_plan_infeasible",
                )

            created: list[dict] = []
            now = utc_now()
            for request, request_id in fresh_requests:
                conn.execute(
                    """
                    INSERT INTO cut_orders (id, roll_id, gaps, status, created_at)
                    VALUES (?, ?, ?, 'pending_report', ?)
                    """,
                    (request_id, roll_id, dump_gaps(sorted(request.gaps)), now),
                )
                for gap in request.gaps:
                    self._set_gap(conn, roll_id, gap, "pending_report", request_id)
                created.append(
                    {
                        "id": request_id,
                        "roll_id": roll_id,
                        "gaps": sorted(request.gaps),
                        "status": "pending_report",
                        "created_at": now,
                        "released_gaps": sorted(request.gaps),
                        "idempotent_replay": False,
                    }
                )

            # Re-check the post-state invariant using exact persisted mandatory set.
            post_mandatory = set(roll.cut_gaps()) | set(roll.unreported_gaps()) | set(fresh_gaps)
            assert completion_plan(roll.frame_count, roll.allowed_gaps, post_mandatory) is not None

        # Preserve request order in the response.
        return [
            replays[request_id] if request_id in replays else next(
                order for order in created if order["id"] == request_id
            )
            for request_id in request_ids
        ]

    def report_cut_order(self, order_id: str, roll_id: str, outcome: str) -> dict:
        """Settle one cut order with the first valid report.

        Valid means: the order exists, belongs to ``roll_id``, and is still
        ``pending_report``.  ``cut`` confirms the release permanently; ``untouched``
        releases the gaps back to free so they may be released again.  Retrying
        the very same outcome replays the recorded result; contradicting the
        first valid report is refused.
        """
        if outcome not in {"cut", "untouched"}:
            raise DomainError(400, "回报结果只能是 cut 或 untouched", "invalid_report_outcome")

        removed: list[int] = []
        with self.db.write_transaction() as conn:
            order = conn.execute("SELECT * FROM cut_orders WHERE id = ?", (order_id,)).fetchone()
            if order is None:
                raise DomainError(404, f"剪单 {order_id} 不存在", "cut_order_not_found")
            if order["roll_id"] != roll_id:
                raise DomainError(
                    409,
                    f"剪单 {order_id} 属于底片卷 {order['roll_id']}，与当前底片卷 {roll_id} 不符",
                    "cut_order_roll_mismatch",
                )

            gaps = load_gaps(order["gaps"])
            if order["status"] != "pending_report":
                if order["report_outcome"] == outcome:
                    # A retry of the same report replays the recorded result.
                    return self._order_dict(order, idempotent=True)
                raise DomainError(
                    409,
                    f"剪单 {order_id} 已按首次有效回报结案为 {order['report_outcome']}，"
                    f"不能再改为 {outcome}",
                    "cut_order_already_reported",
                )

            if outcome == "cut":
                for gap in gaps:
                    self._set_gap(conn, roll_id, gap, "cut", None)
                conn.execute(
                    "UPDATE cut_orders SET status = 'reported_cut', reported_at = ?, report_outcome = 'cut' WHERE id = ?",
                    (utc_now(), order_id),
                )
            else:
                for gap in gaps:
                    row = conn.execute(
                        "SELECT cut_order_id FROM gap_state WHERE roll_id = ? AND gap = ?",
                        (roll_id, gap),
                    ).fetchone()
                    if row and row["cut_order_id"] == order_id:
                        self._clear_gap(conn, roll_id, gap)
                        removed.append(gap)
                conn.execute(
                    "UPDATE cut_orders SET status = 'reported_untouched', reported_at = ?, report_outcome = 'untouched' WHERE id = ?",
                    (utc_now(), order_id),
                )

            updated = conn.execute("SELECT * FROM cut_orders WHERE id = ?", (order_id,)).fetchone()
            result = self._order_dict(updated)
            result["released_gaps"] = sorted(removed)
        return result

    def _order_dict(self, row: sqlite3.Row, idempotent: bool = False) -> dict:
        return {
            "id": row["id"],
            "roll_id": row["roll_id"],
            "gaps": load_gaps(row["gaps"]),
            "status": row["status"],
            "created_at": row["created_at"],
            "reported_at": row["reported_at"],
            "report_outcome": row["report_outcome"],
            "idempotent_replay": idempotent,
        }

    def get_cut_order(self, order_id: str) -> dict:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM cut_orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise DomainError(404, f"剪单 {order_id} 不存在", "cut_order_not_found")
        return self._order_dict(row)

    def create_scan(self, payload) -> dict:
        scan_id = payload.id.strip()
        if not scan_id:
            raise DomainError(400, "扫描申请编号不能为空", "invalid_scan_id")

        with self.db.write_transaction() as conn:
            roll = self._load_roll(conn, payload.roll_id)
            if not (1 <= payload.start_frame <= payload.end_frame <= roll.frame_count):
                raise DomainError(
                    400,
                    f"扫描范围必须落在 1–{roll.frame_count} 格内",
                    "scan_range_out_of_roll",
                )

            crossed = crossed_gaps(payload.start_frame, payload.end_frame, roll.cut_gaps())
            pending_crossed = crossed_gaps(
                payload.start_frame, payload.end_frame, roll.unreported_gaps()
            )
            if crossed:
                raise DomainError(
                    409,
                    f"扫描范围跨过已剪的剪口 {crossed}，会切开片段，退回",
                    "scan_crosses_cut_gap",
                )
            if pending_crossed:
                raise DomainError(
                    409,
                    f"扫描范围跨过待回报的剪口 {pending_crossed}，退回",
                    "scan_crosses_pending_cut_gap",
                )

            existing = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
            if existing:
                if (
                    existing["roll_id"] == roll.id
                    and existing["start_frame"] == payload.start_frame
                    and existing["end_frame"] == payload.end_frame
                    and existing["status"] == "pending"
                ):
                    result = self._scan_dict(existing)
                    result["idempotent_replay"] = True
                    return result
                raise DomainError(
                    409, f"扫描申请编号 {scan_id} 已存在", "scan_exists"
                )

            now = utc_now()
            conn.execute(
                """
                INSERT INTO scans (id, roll_id, start_frame, end_frame, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (scan_id, roll.id, payload.start_frame, payload.end_frame, now),
            )
            row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
            return self._scan_dict(row)

    def complete_scan(self, scan_id: str) -> dict:
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
            if row is None:
                raise DomainError(404, f"扫描申请 {scan_id} 不存在", "scan_not_found")
            if row["status"] == "completed":
                return self._scan_dict(row, idempotent=True)
            conn.execute(
                "UPDATE scans SET status = 'completed', completed_at = ? WHERE id = ?",
                (utc_now(), scan_id),
            )
            updated = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
            return self._scan_dict(updated)

    def get_scan(self, scan_id: str) -> dict:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if row is None:
            raise DomainError(404, f"扫描申请 {scan_id} 不存在", "scan_not_found")
        return self._scan_dict(row)

    def _scan_dict(self, row: sqlite3.Row, idempotent: bool = False) -> dict:
        return {
            "id": row["id"],
            "roll_id": row["roll_id"],
            "start_frame": row["start_frame"],
            "end_frame": row["end_frame"],
            "status": row["status"],
            "created_at": row["created_at"],
            "completed_at": row["completed_at"],
            "idempotent_replay": idempotent,
        }

    def list_attempts(self, ref: str | None = None) -> list[dict]:
        """Read the refusal audit trail (rejected requests keep their reason)."""
        with self.db.read_connection() as conn:
            if ref is None:
                rows = conn.execute(
                    "SELECT * FROM attempts ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM attempts WHERE ref = ? ORDER BY id", (ref,)
                ).fetchall()
        return [
            {
                "id": row["id"],
                "kind": row["kind"],
                "ref": row["ref"],
                "payload": json.loads(row["payload"]) if row["payload"] else None,
                "accepted": bool(row["accepted"]),
                "reason_code": row["reason_code"],
                "reason": row["reason"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def list_scan_orderable_pieces(self, roll_id: str) -> dict:
        """Return the legal strips available for scanning right now.

        Pieces are built from every finalized cut plus the boundary of the roll.
        A strip may only be scanned whole; if a pending report sits inside a
        strip, that strip is listed as blocked until the report settles.
        """
        roll = self.get_roll(roll_id)
        boundaries = (0, *roll.cut_gaps(), roll.frame_count)
        pieces: list[dict] = []
        for left, right in itertools.pairwise(boundaries):
            start_frame, end_frame = left + 1, right
            pending = crossed_gaps(start_frame, end_frame, roll.unreported_gaps())
            pieces.append(
                {
                    "start_frame": start_frame,
                    "end_frame": end_frame,
                    "frames": end_frame - start_frame + 1,
                    "compliant": 3 <= end_frame - start_frame + 1 <= 6,
                    "blocked_by_pending_gaps": pending,
                }
            )
        plan = completion_plan(roll.frame_count, roll.allowed_gaps, set(roll.cut_gaps()) | set(roll.unreported_gaps()))
        return {
            "roll_id": roll.id,
            "frame_count": roll.frame_count,
            "cut_gaps": roll.cut_gaps(),
            "pending_report_gaps": roll.unreported_gaps(),
            "pieces": pieces,
            "future_cut_plan": plan.as_dict() if plan else None,
        }
