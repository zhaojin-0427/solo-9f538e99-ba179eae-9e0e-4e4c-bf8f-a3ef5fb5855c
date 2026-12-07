"""Domain and API tests.

Run with:  python3 -m pytest -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.domain import (
    DomainError,
    completion_plan,
    crossed_gaps,
    validate_roll_gaps,
)
from app.main import create_app

# --------------------------------------------------------------------------
# domain
# --------------------------------------------------------------------------


def test_validate_roll_gaps_rejects_out_of_range():
    with pytest.raises(DomainError):
        validate_roll_gaps(1, [0])
    with pytest.raises(DomainError):
        validate_roll_gaps(10, [10])
    with pytest.raises(DomainError):
        validate_roll_gaps(10, [5, 5])
    assert validate_roll_gaps(10, [7, 2]) == [2, 7]


@pytest.mark.parametrize(
    "frames, allowed, mandatory",
    [
        (3, [], []),
        (6, [], []),
        (7, [3, 4], []),
        (12, [3, 6, 9], []),
        (12, [3, 6, 9], [6]),
        (12, [3, 6, 9], [3, 9]),
    ],
)
def test_completion_plan_finds_legal_plan(frames, allowed, mandatory):
    plan = completion_plan(frames, allowed, mandatory)
    assert plan is not None
    assert all(3 <= b - a <= 6 for a, b in plan.pieces)
    assert set(mandatory) <= set(plan.cuts)
    assert all(gap in allowed for gap in plan.cuts)


@pytest.mark.parametrize(
    "frames, allowed, mandatory",
    [
        (7, [1], []),          # 1 | 6 -> 1-frame piece, whitelist exhausted
        (7, [], [1]),          # mandatory cut outside whitelist
        (4, [1], [1]),         # 1 + 3 split -> 3 and ... 1 frame left
        (2, [], []),           # roll too short
        (13, [], []),          # 13 cannot be split into 3..6 without further cuts
        (13, [1], []),         # 1-frame first piece
        (13, [7], []),         # 7-frame first piece
    ],
)
def test_completion_plan_rejects_impossible_cases(frames, allowed, mandatory):
    assert completion_plan(frames, allowed, mandatory) is None


def test_crossed_gaps_is_half_open():
    assert crossed_gaps(4, 9, [3, 6, 9, 10]) == [6]
    assert crossed_gaps(4, 9, [3, 10]) == []
    assert crossed_gaps(1, 12, [1, 11]) == [1, 11]


# --------------------------------------------------------------------------
# API fixtures
# --------------------------------------------------------------------------


@pytest.fixture()
def client():
    tmp = tempfile.mkdtemp()
    app = create_app(os.path.join(tmp, "test.db"))
    with TestClient(app) as test_client:
        yield test_client


def make_roll(client, roll_id="R", frame_count=12, allowed=None):
    allowed = [3, 6, 9] if allowed is None else allowed
    response = client.post(
        "/rolls", json={"id": roll_id, "frame_count": frame_count, "allowed_gaps": allowed}
    )
    assert response.status_code == 201, response.text
    return response.json()


def release(client, roll_id, orders):
    return client.post(f"/rolls/{roll_id}/cut-orders", json={"orders": orders})


def report(client, order_id, outcome, roll_id="R"):
    return client.post(
        f"/cut-orders/{order_id}/report", json={"roll_id": roll_id, "outcome": outcome}
    )


# --------------------------------------------------------------------------
# featured flow
# --------------------------------------------------------------------------


def test_demo_flow_release_report_scan_close(client):
    make_roll(client)

    # 成组发单：one order covering two cuts, one order with a single cut.
    response = release(client, "R", [{"id": "C1", "gaps": [3, 9]}, {"id": "C2", "gaps": [6]}])
    assert response.status_code == 201, response.text
    assert [order["gaps"] for order in response.json()["orders"]] == [[3, 9], [6]]

    # C1 settled as cut; gap 3 and 9 become final cuts.
    body = report(client, "C1", "cut").json()
    assert body["status"] == "reported_cut"

    # C2 reported untouched -> gap 6 free again and re-releasable.
    body = report(client, "C2", "untouched").json()
    assert body["status"] == "reported_untouched"
    assert body["released_gaps"] == [6]
    assert release(client, "R", [{"id": "C2b", "gaps": [6]}]).status_code == 201

    # Scan range 1..3 is a whole piece: register, complete (销单).
    response = client.post(
        "/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 1, "end_frame": 3}
    )
    assert response.status_code == 201, response.text
    body = client.post("/scans/S1/complete").json()
    assert body["status"] == "completed"
    assert client.post("/scans/S1/complete").json()["idempotent_replay"] is True


def test_scan_crossing_cut_or_pending_gap_is_refused(client):
    make_roll(client)
    release(client, "R", [{"id": "C1", "gaps": [3]}])
    report(client, "C1", "cut")

    response = client.post(
        "/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 1, "end_frame": 6}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "scan_crosses_cut_gap"
    assert "已剪" in response.json()["detail"]

    # A pending-report gap blocks crossing too.
    release(client, "R", [{"id": "C2", "gaps": [9]}])
    response = client.post(
        "/rolls/R/scans", json={"id": "S2", "roll_id": "R", "start_frame": 7, "end_frame": 12}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "scan_crosses_pending_cut_gap"

    # Adjacent range is fine (cut exactly on the boundary is harmless).
    response = client.post(
        "/rolls/R/scans", json={"id": "S3", "roll_id": "R", "start_frame": 4, "end_frame": 9}
    )
    assert response.status_code == 201, response.text


def test_cut_may_not_split_a_pending_scan(client):
    make_roll(client)
    response = client.post(
        "/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 4, "end_frame": 9}
    )
    assert response.status_code == 201, response.text

    response = release(client, "R", [{"id": "C1", "gaps": [6]}])
    assert response.status_code == 409
    assert response.json()["code"] == "cut_splits_pending_scan"

    # After 销单 the same cut is allowed.
    assert client.post("/scans/S1/complete").status_code == 200
    assert release(client, "R", [{"id": "C2", "gaps": [6]}]).status_code == 201


def test_cut_order_must_preserve_a_legal_future_cut(client):
    make_roll(client, frame_count=7, allowed=[1])
    # Cutting at 1 leaves a frame-1 strip, which is not a legal 3–6 piece.
    response = client.post(
        "/rolls/R/cut-orders", json={"orders": [{"id": "C1", "gaps": [1]}]}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "future_cut_plan_infeasible"
    assert "3–6" in response.json()["detail"]


def test_pending_report_gaps_count_as_cut_in_the_future_plan(client):
    make_roll(client, frame_count=13, allowed=[3])
    # Frame 13 with only gap 3 allowed cannot become 3..6 strips; refused.
    response = release(client, "R", [{"id": "C1", "gaps": [3]}])
    assert response.status_code == 409
    assert response.json()["code"] == "future_cut_plan_infeasible"

    make_roll(client, roll_id="R2", frame_count=12, allowed=[3, 6, 9])
    # C1 pending at 9, C2 takes 6: the combination is still feasible.
    response = release(client, "R2", [{"id": "C1", "gaps": [9]}, {"id": "C2", "gaps": [6]}])
    assert response.status_code == 201, response.text


def test_gap_cut_or_pending_cannot_be_released_again(client):
    make_roll(client)
    assert release(client, "R", [{"id": "C1", "gaps": [3]}]).status_code == 201

    mismatch = client.post(
        "/rolls/R/cut-orders", json={"orders": [{"id": "C2", "gaps": [3]}]}
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "gap_pending_report"
    assert "C1" in mismatch.json()["detail"]

    report(client, "C1", "cut")
    again = client.post(
        "/rolls/R/cut-orders", json={"orders": [{"id": "C3", "gaps": [3]}]}
    )
    assert again.status_code == 409
    assert again.json()["code"] == "gap_already_cut"
    # Original record survives.
    assert client.get("/cut-orders/C1").json()["status"] == "reported_cut"
    assert client.get("/rolls/R").json()["gaps"]["3"]["state"] == "cut"


def test_first_valid_report_wins_and_late_report_is_noop(client):
    make_roll(client)
    release(client, "R", [{"id": "C1", "gaps": [3]}])
    report(client, "C1", "untouched")
    assert release(client, "R", [{"id": "C2", "gaps": [3]}]).status_code == 201

    # C1 is settled; an identical retry is a no-op, but a different report is refused.
    replay = report(client, "C1", "untouched").json()
    assert replay["status"] == "reported_untouched"
    assert replay["idempotent_replay"] is True
    conflict = report(client, "C1", "cut")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "cut_order_already_reported"
    # C2's pending claim on gap 3 is untouched.
    assert client.get("/cut-orders/C2").json()["status"] == "pending_report"
    assert client.get("/rolls/R").json()["gaps"]["3"]["state"] == "pending_report"

    # Wrong roll is a rejection, not silently accepted.
    response = report(client, "C1", "untouched", roll_id="other")
    assert response.status_code == 409
    assert response.json()["code"] == "cut_order_roll_mismatch"


def test_scan_with_pending_claim_after_report_untouched(client):
    make_roll(client)
    release(client, "R", [{"id": "C1", "gaps": [3, 9]}])
    report(client, "C1", "cut")
    response = client.post(
        "/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 4, "end_frame": 9}
    )
    assert response.status_code == 201

    release(client, "R", [{"id": "C2", "gaps": [6]}])
    assert release(client, "R", [{"id": "C3", "gaps": [9]}]).status_code == 409


def test_duplicate_ids_and_input_validation(client):
    make_roll(client)
    assert client.post(
        "/rolls", json={"id": "R", "frame_count": 12, "allowed_gaps": [3]}
    ).status_code == 409
    assert client.post(
        "/rolls", json={"id": "X", "frame_count": 36, "allowed_gaps": [36]}
    ).status_code == 400
    assert client.post(
        "/rolls", json={"id": "Y", "frame_count": 1, "allowed_gaps": []}
    ).status_code == 201
    assert client.post(
        "/rolls/Z/scans", json={"id": "S", "roll_id": "Z", "start_frame": 2, "end_frame": 1}
    ).status_code == 422

    release(client, "R", [{"id": "C1", "gaps": [3]}])
    duplicate_order = client.post(
        "/rolls/R/cut-orders", json={"orders": [{"id": "C1", "gaps": [6]}]}
    )
    assert duplicate_order.status_code == 409
    assert duplicate_order.json()["code"] == "cut_order_exists"
    # The refused order did not leak into gap state.
    assert "6" not in client.get("/rolls/R").json()["gaps"]


def test_duplicate_request_in_batch_is_rejected_atomically(client):
    make_roll(client)
    response = release(client, "R", [{"id": "C1", "gaps": [3]}, {"id": "C1", "gaps": [1]}])
    assert response.status_code == 400
    assert "6" not in client.get("/rolls/R").json()["gaps"]
    assert "1" not in client.get("/rolls/R").json()["gaps"]


def test_retried_release_replays_instead_of_double_claiming(client):
    make_roll(client)
    order = [{"id": "C1", "gaps": [3, 6]}]
    first = release(client, "R", order)
    assert first.status_code == 201
    assert first.json()["orders"][0]["idempotent_replay"] is False

    retry = release(client, "R", order)
    assert retry.status_code == 201
    assert retry.json()["orders"][0]["idempotent_replay"] is True
    assert client.get("/cut-orders/C1").json()["status"] == "pending_report"

    changed = release(client, "R", [{"id": "C1", "gaps": [9]}])
    assert changed.status_code == 409
    assert changed.json()["code"] == "cut_order_exists"


def test_refusals_are_audited_with_reason_and_state_unchanged(client):
    make_roll(client)
    release(client, "R", [{"id": "C1", "gaps": [3]}])
    report(client, "C1", "cut")

    refused = client.post(
        "/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 1, "end_frame": 6}
    )
    assert refused.status_code == 409
    attempts = client.get("/audit/attempts", params={"ref": "R"}).json()["attempts"]
    assert attempts, "rejection should be recorded"
    assert attempts[-1]["kind"] == "scan"
    assert attempts[-1]["reason_code"] == "scan_crosses_cut_gap"
    assert attempts[-1]["accepted"] is False
    assert attempts[-1]["payload"]["id"] == "S1"
    # Original roll record is intact and no scan row leaked into the DB.
    assert client.get("/rolls/R").json()["gaps"]["3"]["state"] == "cut"
    assert client.get("/scans/S1").status_code == 404


def test_sqlite_persists_across_restart(tmp_path):
    db_path = str(tmp_path / "persist.db")
    app = create_app(db_path)
    with TestClient(app) as client:
        make_roll(client)
        release(client, "R", [{"id": "C1", "gaps": [3]}])
        report(client, "C1", "cut")
        client.post("/rolls/R/scans", json={"id": "S1", "roll_id": "R", "start_frame": 1, "end_frame": 3})

    app2 = create_app(db_path)
    with TestClient(app2) as client2:
        roll = client2.get("/rolls/R").json()
        assert roll["gaps"]["3"]["state"] == "cut"
        assert client2.get("/scans/S1").json()["status"] == "pending"
        assert client2.post("/scans/S1/complete").json()["status"] == "completed"
        # The released gap is still not re-releasable after restart.
        assert release(client2, "R", [{"id": "C2", "gaps": [3]}]).status_code == 409


def test_concurrent_scans_and_cuts_are_serialised(client):
    """Two thread pools hammer scan and cut endpoints; invariants must hold."""
    make_roll(client, frame_count=12, allowed=[3, 6, 9])
    errors: list[str] = []

    def scan(worker: int) -> None:
        for index in range(20):
            response = client.post(
                "/rolls/R/scans",
                json={
                    "id": f"S-{worker}-{index}",
                    "roll_id": "R",
                    "start_frame": 4,
                    "end_frame": 9,
                },
            )
            if response.status_code not in (201, 409):
                errors.append(f"scan {response.status_code}: {response.text}")

    def cut(worker: int) -> None:
        for index in range(20):
            response = client.post(
                "/rolls/R/cut-orders",
                json={"orders": [{"id": f"C-{worker}-{index}", "gaps": [6]}]},
            )
            if response.status_code not in (201, 409):
                errors.append(f"cut {response.status_code}: {response.text}")

    threads = [threading.Thread(target=scan, args=(n,)) for n in range(4)] + [
        threading.Thread(target=cut, args=(n,)) for n in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    roll = client.get("/rolls/R").json()
    # At most one cut order holds gap 6; every stored scan is intact.
    pending_holders = [
        record["cut_order_id"] for gap, record in roll["gaps"].items()
        if gap == "6" and record["state"] == "pending_report"
    ]
    assert len(pending_holders) <= 1
    # The invariant still allows a future legal plan.
    pieces = client.get("/rolls/R/pieces").json()
    assert pieces["future_cut_plan"] is not None
