#!/usr/bin/env python3
"""End-to-end demo against a running container:  python3 scripts/demo.py [base_url]

Flow: register roll -> grouped release -> report cut / untouched -> scan ->
complete scan (销单) -> verify a released cut is refused afterwards.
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
    step("查看被拒记录（原记录保留）", "GET", "/audit/attempts?ref=R1")


if __name__ == "__main__":
    main()
