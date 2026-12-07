"""Sleeve storage (装套) tests: vouchers, slots, re-cut lookups.

Run with:  python3 -m pytest -q
"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app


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


def cut(client, roll_id, order_id, gaps):
    response = release(client, roll_id, [{"id": order_id, "gaps": gaps}])
    assert response.status_code == 201, response.text
    response = report(client, order_id, "cut", roll_id)
    assert response.status_code == 200, response.text
    return response.json()


def load(client, voucher_id, roll_id, start, end, slot):
    return client.post(
        f"/rolls/{roll_id}/sleeve-loads",
        json={
            "id": voucher_id,
            "roll_id": roll_id,
            "start_frame": start,
            "end_frame": end,
            "slot": slot,
        },
    )


def move(client, voucher_id, new_voucher_id, slot):
    return client.post(
        f"/sleeve-vouchers/{voucher_id}/moves", json={"id": new_voucher_id, "slot": slot}
    )


def find(client, voucher_id):
    return client.get(f"/sleeve-vouchers/{voucher_id}/strips")


# --------------------------------------------------------------------------
# 装套
# --------------------------------------------------------------------------


def test_load_sleeve_issues_voucher_and_enforces_whole_strip(client):
    make_roll(client)
    cut(client, "R", "C1", [3, 6, 9])

    body = load(client, "V1", "R", 1, 3, "A-01")
    assert body.status_code == 201, body.text
    voucher = body.json()
    assert voucher["kind"] == "load"
    assert voucher["status"] == "current"
    assert voucher["slot"] == "A-01"
    assert voucher["idempotent_replay"] is False

    # 同一条装套重试 -> 幂等重放；换内容 -> 拒绝。
    replay = load(client, "V1", "R", 1, 3, "A-01")
    assert replay.status_code == 201
    assert replay.json()["idempotent_replay"] is True
    assert load(client, "V1", "R", 4, 6, "A-09").status_code == 409

    # 一条最多占一槽；一槽只放一条。
    assert load(client, "V2", "R", 1, 3, "A-02").json()["code"] == "strip_already_stored"
    assert load(client, "V3", "R", 4, 6, "A-01").json()["code"] == "slot_occupied"

    # 只收按实剪边界划出的 3–6 格整条。
    assert load(client, "V4", "R", 1, 6, "X").json()["code"] == "strip_crosses_cut_gap"
    assert load(client, "V5", "R", 2, 4, "X").json()["code"] == "strip_not_on_cut_boundary"
    assert load(client, "V6", "R", 1, 2, "X").json()["code"] == "strip_length_not_compliant"
    assert load(client, "V7", "R", 1, 3, "").status_code == 422

    # 卷端也算实剪边界。
    assert load(client, "V8", "R", 10, 12, "A-03").status_code == 201

    # 路径与请求体的卷号必须一致；卷不存在 -> 404。
    assert load(client, "V9", "R", 4, 6, "A-04").status_code == 201
    mismatch = client.post(
        "/rolls/R/sleeve-loads",
        json={"id": "V10", "roll_id": "OTHER", "start_frame": 4, "end_frame": 6, "slot": "A-05"},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "sleeve_roll_mismatch"
    assert load(client, "V11", "NOPE", 1, 3, "A-06").status_code == 404


def test_move_requires_current_voucher_and_free_slot(client):
    make_roll(client)
    cut(client, "R", "C1", [3, 6, 9])
    load(client, "V1", "R", 1, 3, "A-01")
    load(client, "V2", "R", 4, 6, "A-02")

    # 目标槽已占 -> 退回，原址照旧。
    response = move(client, "V1", "V3", "A-02")
    assert response.status_code == 409
    assert response.json()["code"] == "slot_occupied"
    assert client.get("/sleeve-vouchers/V1").json()["status"] == "current"
    slots = {row["slot"]: row for row in client.get("/sleeve-slots").json()["slots"]}
    assert slots["A-01"]["current_voucher_id"] == "V1"

    # 原地换槽无意义。
    assert move(client, "V1", "V3", "A-01").json()["code"] == "slot_unchanged"

    # 正常换槽：发新凭条，旧凭条作废留档，旧槽腾出。
    body = move(client, "V1", "V3", "B-01")
    assert body.status_code == 201, body.text
    assert body.json()["kind"] == "move"
    assert body.json()["supersedes"] == "V1"
    assert client.get("/sleeve-vouchers/V1").json()["status"] == "superseded"
    assert client.get("/sleeve-vouchers/V3").json()["status"] == "current"

    # 换槽请求重试 -> 幂等重放。
    replay = move(client, "V1", "V3", "B-01")
    assert replay.status_code == 201
    assert replay.json()["idempotent_replay"] is True

    # 旧凭条换槽被退回。
    expired = move(client, "V1", "V4", "B-02")
    assert expired.status_code == 409
    assert expired.json()["code"] == "voucher_expired"

    # 腾出的旧槽可再放别条；新凭条可继续换槽。
    assert load(client, "V5", "R", 7, 9, "A-01").status_code == 201
    assert move(client, "V3", "V6", "A-05").status_code == 201

    # 凭条不存在 -> 404；拒绝留痕。
    assert move(client, "NOPE", "V7", "B-03").status_code == 404
    attempts = client.get("/audit/attempts", params={"ref": "V1"}).json()["attempts"]
    move_attempts = [a for a in attempts if a["kind"] == "sleeve_move"]
    assert {a["reason_code"] for a in move_attempts} >= {"slot_occupied", "voucher_expired"}


# --------------------------------------------------------------------------
# 待回报剪口切入：暂缓与恢复
# --------------------------------------------------------------------------


def test_pending_cut_pauses_and_untouched_restores(client):
    make_roll(client)
    cut(client, "R", "C1", [6])
    load(client, "V1", "R", 1, 6, "A-01")

    # 待回报的剪口切入在架片条：查询标待核，原槽继续占用。
    assert release(client, "R", [{"id": "C2", "gaps": [3]}]).status_code == 201
    found = find(client, "V1").json()
    assert found["strips"] == [
        {
            "start_frame": 1,
            "end_frame": 6,
            "frames": 6,
            "status": "pending_check",
            "slot": "A-01",
            "current_voucher_id": "V1",
            "blocked_by_pending_gaps": [3],
        }
    ]
    slot = client.get("/sleeve-slots").json()["slots"][0]
    assert slot["status"] == "pending_check"
    assert slot["slot"] == "A-01"

    # 暂缓换槽。
    paused = move(client, "V1", "V2", "B-01")
    assert paused.status_code == 409
    assert paused.json()["code"] == "strip_pending_check"

    # 暂缓装套：7–12 被待回报剪口 9 切入。
    assert release(client, "R", [{"id": "C3", "gaps": [9]}]).status_code == 201
    blocked = load(client, "V9", "R", 7, 12, "A-09")
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "strip_pending_check"

    # 报未动：恢复可取、可装。
    assert report(client, "C2", "untouched").json()["status"] == "reported_untouched"
    assert report(client, "C3", "untouched").json()["status"] == "reported_untouched"
    assert find(client, "V1").json()["strips"][0]["status"] == "stored"
    assert move(client, "V1", "V2", "B-01").status_code == 201
    assert load(client, "V9", "R", 7, 12, "A-09").status_code == 201

    # 暂缓装套的拒绝留痕可查。
    attempts = client.get("/audit/attempts", params={"ref": "R"}).json()["attempts"]
    assert any(
        a["kind"] == "sleeve_load" and a["reason_code"] == "strip_pending_check"
        for a in attempts
    )


# --------------------------------------------------------------------------
# 重剪后凭旧凭条找片
# --------------------------------------------------------------------------


def test_recut_frees_slot_and_old_voucher_finds_substrips(client):
    make_roll(client)
    cut(client, "R", "C1", [6])
    load(client, "V1", "R", 1, 6, "A-01")

    # 重剪：剪口 3 把 1–6 剪成两条子条，报已剪腾出原槽。
    assert release(client, "R", [{"id": "C2", "gaps": [3]}]).status_code == 201
    settled = report(client, "C2", "cut").json()
    assert settled["freed_slots"] == [
        {"slot": "A-01", "start_frame": 1, "end_frame": 6, "voided_voucher_id": "V1"}
    ]
    assert client.get("/sleeve-vouchers/V1").json()["status"] == "void"
    assert client.get("/sleeve-slots").json()["slots"] == []

    # 旧凭条换槽被退回（片条已重剪）。
    voided = move(client, "V1", "V2", "B-01")
    assert voided.status_code == 409
    assert voided.json()["code"] == "voucher_voided"

    # 原范围已跨实剪剪口，不能再整条装套（不会触发主键冲突）。
    assert load(client, "V6", "R", 1, 6, "A-01").json()["code"] == "strip_crosses_cut_gap"

    # 凭旧凭条查：两条子条都待归位。
    found = find(client, "V1").json()
    assert found["voucher_status"] == "void"
    assert found["issued_slot"] == "A-01"
    assert [(s["start_frame"], s["end_frame"], s["status"]) for s in found["strips"]] == [
        (1, 3, "awaiting_return"),
        (4, 6, "awaiting_return"),
    ]

    # 两个子条分开归位。
    assert load(client, "V3", "R", 1, 3, "B-01").status_code == 201
    assert load(client, "V4", "R", 4, 6, "B-02").status_code == 201

    # 旧凭条查到各子条现址；旧槽另装别条后凭条也照查。
    assert load(client, "V5", "R", 7, 12, "A-01").status_code == 201
    found = find(client, "V1").json()
    assert [(s["start_frame"], s["end_frame"], s["status"], s["slot"]) for s in found["strips"]] == [
        (1, 3, "stored", "B-01"),
        (4, 6, "stored", "B-02"),
    ]
    assert [s["current_voucher_id"] for s in found["strips"]] == ["V3", "V4"]

    # 现址与槽位总览一致（同一份已入账的数据）。
    slots = {row["slot"] for row in client.get("/sleeve-slots").json()["slots"]}
    assert slots == {"B-01", "B-02", "A-01"}


def test_voucher_lookup_survives_restart(tmp_path):
    db_path = str(tmp_path / "persist.db")
    app = create_app(db_path)
    with TestClient(app) as client:
        make_roll(client)
        cut(client, "R", "C1", [6])
        load(client, "V1", "R", 1, 6, "A-01")
        release(client, "R", [{"id": "C2", "gaps": [3]}])
        report(client, "C2", "cut")
        load(client, "V3", "R", 1, 3, "B-01")

    app2 = create_app(db_path)
    with TestClient(app2) as client2:
        # 服务重启，凭条也照查。
        found = find(client2, "V1").json()
        assert found["voucher_status"] == "void"
        assert [(s["start_frame"], s["end_frame"], s["status"], s["slot"]) for s in found["strips"]] == [
            (1, 3, "stored", "B-01"),
            (4, 6, "awaiting_return", None),
        ]
        assert move(client2, "V1", "V9", "B-09").json()["code"] == "voucher_voided"
        assert move(client2, "V3", "V9", "B-09").status_code == 201


def test_voucher_not_found(client):
    assert client.get("/sleeve-vouchers/NOPE").status_code == 404
    assert find(client, "NOPE").status_code == 404
