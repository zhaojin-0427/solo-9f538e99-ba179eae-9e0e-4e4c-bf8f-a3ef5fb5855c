#!/usr/bin/env python3
"""End-to-end demo against a running container:  python3 scripts/demo.py [base_url]

Flow: register roll -> grouped release -> report cut / untouched -> scan ->
complete scan (销单) -> verify a released cut is refused afterwards.

Sleeve flow (重剪后找片): shelve a 6-frame strip -> a pending cut pauses it
(待核) -> report cut frees the slot -> shelve the two sub-strips separately
-> the OLD voucher still finds both sub-strips at their new slots -> the old
voucher is refused when used for a slot change.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        BASE + path, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def step(label: str, method: str, path: str, body: dict | None = None) -> dict:
    status, payload = call(method, path, body)
    print(f"[{status}] {label}: {json.dumps(payload, ensure_ascii=False)}")
    return payload


def main() -> None:
    print("== 剪片与扫描 ==")
    step("登记底片卷 R1（12 格，格缝 3/6/9 可剪）", "POST", "/rolls",
         {"id": "R1", "frame_count": 12, "allowed_gaps": [3, 6, 9]})
    step("成组发单 C1=[3,9], C2=[6]", "POST", "/rolls/R1/cut-orders",
         {"orders": [{"id": "C1", "gaps": [3, 9]}, {"id": "C2", "gaps": [6]}]})
    step("凭单回报 C1 已剪", "POST", "/cut-orders/C1/report",
         {"roll_id": "R1", "outcome": "cut"})
    step("凭单回报 C2 未动，剪口 6 可再领", "POST", "/cut-orders/C2/report",
         {"roll_id": "R1", "outcome": "untouched"})
    step("扫描登记 S1：4–9 格（相连且未被剪口切开）", "POST", "/rolls/R1/scans",
         {"id": "S1", "roll_id": "R1", "start_frame": 4, "end_frame": 9})
    step("扫完销单", "POST", "/scans/S1/complete")
    step("尝试把扫描范围跨过已剪剪口 3（应退回）", "POST", "/rolls/R1/scans",
         {"id": "S2", "roll_id": "R1", "start_frame": 1, "end_frame": 6})
    step("查看可扫描片段与未来合规剪法", "GET", "/rolls/R1/pieces")

    print("== 装套与重剪后找片 ==")
    step("再剪开剪口 6（片条 1–3 / 4–6 / 7–9 / 10–12 成形）", "POST", "/rolls/R1/cut-orders",
         {"orders": [{"id": "C3", "gaps": [6]}]})
    step("凭单回报 C3 已剪", "POST", "/cut-orders/C3/report",
         {"roll_id": "R1", "outcome": "cut"})
    step("装套 V1：片条 4–6 入槽 A-01", "POST", "/rolls/R1/sleeve-loads",
         {"id": "V1", "roll_id": "R1", "start_frame": 4, "end_frame": 6, "slot": "A-01"})
    step("换槽 V1 -> V2：A-01 换到 A-02", "POST", "/sleeve-vouchers/V1/moves",
         {"id": "V2", "slot": "A-02"})
    step("旧凭条 V1 再换槽（应退回：凭条过期）", "POST", "/sleeve-vouchers/V1/moves",
         {"id": "V3", "slot": "A-03"})

    print("== 重剪后凭旧凭条找片 ==")
    step("登记底片卷 R2（12 格，格缝 3/6/9 可剪）", "POST", "/rolls",
         {"id": "R2", "frame_count": 12, "allowed_gaps": [3, 6, 9]})
    step("剪开剪口 6 并回报已剪", "POST", "/rolls/R2/cut-orders",
         {"orders": [{"id": "R2-C1", "gaps": [6]}]})
    step("凭单回报 R2-C1 已剪", "POST", "/cut-orders/R2-C1/report",
         {"roll_id": "R2", "outcome": "cut"})
    step("装套 W1：片条 1–6 入槽 B-01", "POST", "/rolls/R2/sleeve-loads",
         {"id": "W1", "roll_id": "R2", "start_frame": 1, "end_frame": 6, "slot": "B-01"})
    step("领剪 R2-C2=[3]（切入在架片条 1–6）", "POST", "/rolls/R2/cut-orders",
         {"orders": [{"id": "R2-C2", "gaps": [3]}]})
    step("待核期间换槽（应退回：暂缓换槽）", "POST", "/sleeve-vouchers/W1/moves",
         {"id": "W2", "slot": "B-02"})
    step("凭 W1 查：片条标待核，原槽继续占用", "GET", "/sleeve-vouchers/W1/strips")
    step("凭单回报 R2-C2 已剪（腾出原槽 B-01）", "POST", "/cut-orders/R2-C2/report",
         {"roll_id": "R2", "outcome": "cut"})
    step("凭 W1 查：两条子条待归位", "GET", "/sleeve-vouchers/W1/strips")
    step("子条 1–3 归位槽 C-01（凭条 W3）", "POST", "/rolls/R2/sleeve-loads",
         {"id": "W3", "roll_id": "R2", "start_frame": 1, "end_frame": 3, "slot": "C-01"})
    step("子条 4–6 归位槽 C-02（凭条 W4）", "POST", "/rolls/R2/sleeve-loads",
         {"id": "W4", "roll_id": "R2", "start_frame": 4, "end_frame": 6, "slot": "C-02"})
    step("凭旧凭条 W1 查：两个子条分开归位后的现址", "GET", "/sleeve-vouchers/W1/strips")
    step("旧凭条 W1 换槽（应退回：片条已重剪）", "POST", "/sleeve-vouchers/W1/moves",
         {"id": "W5", "slot": "C-03"})
    step("槽位总览", "GET", "/sleeve-slots")
    step("查看被拒记录（原记录保留）", "GET", "/audit/attempts")


if __name__ == "__main__":
    main()
