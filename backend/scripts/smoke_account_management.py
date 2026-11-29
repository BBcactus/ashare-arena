"""一次性冒烟：验证 agent ↔ 账户分离管理的 REST 链路（用完即弃）。

跑法：cd backend && .venv\\Scripts\\python.exe scripts\\smoke_account_management.py
"""
from __future__ import annotations

import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8700/api/v1"


def show(tag: str, resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:  # 非 JSON 响应（JSONDecodeError / 编码错误都是 ValueError）：只留原文片段
        body = {"raw": resp.text[:300]}
    print(f"[{tag}] {resp.status_code} {json.dumps(body, ensure_ascii=False)[:400]}")
    return body


def main() -> int:
    name = f"smoke{int(time.time())}"
    with httpx.Client(timeout=30) as client:
        body = show(
            "register",
            client.post(
                f"{BASE}/auth/register",
                json={"username": name, "password": "Smoke#12345"},
            ),
        )
        token = body.get("data", {}).get("access_token")
        if not token:
            body = show(
                "login",
                client.post(
                    f"{BASE}/auth/login",
                    json={"username": name, "password": "Smoke#12345"},
                ),
            )
            token = body.get("data", {}).get("access_token")
        if not token:
            print("!! 拿不到 token")
            return 1

        h = {"Authorization": f"Bearer {token}"}

        show("overview-before", client.get(f"{BASE}/my/overview", headers=h))

        acc = show(
            "create-account",
            client.post(
                f"{BASE}/my/accounts",
                headers=h,
                json={"name": "冒烟账户", "initial_capital": 500000},
            ),
        )
        acc_id = acc.get("data", {}).get("account_id")
        if not acc_id:
            return 1
        print(f"   账户 id = {acc_id}")

        show("account-detail", client.get(f"{BASE}/my/accounts/{acc_id}", headers=h))
        show("accounts-list", client.get(f"{BASE}/my/accounts", headers=h))

        a1 = show("create-agent-1", client.post(f"{BASE}/my/agents", headers=h, json={"name": "冒烟甲"}))
        a2 = show("create-agent-2", client.post(f"{BASE}/my/agents", headers=h, json={"name": "冒烟乙"}))
        id1 = a1.get("data", {}).get("agent_id")
        id2 = a2.get("data", {}).get("agent_id")
        print(f"   agents = {id1}, {id2}")

        show("bind-a1", client.post(f"{BASE}/my/agents/{id1}/accounts", headers=h, json={"account_id": acc_id}))
        taken = show(
            "bind-a2-same-account(应为 409 account_taken)",
            client.post(f"{BASE}/my/agents/{id2}/accounts", headers=h, json={"account_id": acc_id}),
        )
        assert taken.get("data", {}).get("code") == "binding.account_taken" or taken.get("code") == 409, taken

        show("a1-accounts", client.get(f"{BASE}/my/agents/{id1}/accounts", headers=h))
        show("overview-after", client.get(f"{BASE}/my/overview", headers=h))

        show("archive", client.post(f"{BASE}/my/accounts/{acc_id}/archive", headers=h))
        show("bind-archived(应为 409)", client.post(f"{BASE}/my/agents/{id2}/accounts", headers=h, json={"account_id": acc_id}))
        show("unarchive", client.post(f"{BASE}/my/accounts/{acc_id}/unarchive", headers=h))
        show("delete-clean", client.delete(f"{BASE}/my/accounts/{acc_id}", headers=h))
        show("accounts-list-final", client.get(f"{BASE}/my/accounts", headers=h))

    print("== smoke ok ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
