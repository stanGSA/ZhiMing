"""The free-quota flow uses existing accounts, balances and administrator permissions."""

import asyncio

import pytest

from memory import quota_requests as rewards
from memory.accounts import AccountError, AccountStore, hash_password
from tests.web.test_accounts import client_for, login, register
from web import create_web_app


async def test_applicant_and_admin_can_complete_and_retry_a_review(project):
    with_store = AccountStore(project / "data/app.db")
    admin = with_store.create("admin@example.test", hash_password("abc12345"))["user_id"]
    with_store.close()
    app = create_web_app(root=project, admin_ids=[admin])
    async with (
        app.router.lifespan_context(app),
        client_for(app) as applicant,
        client_for(app) as reviewer,
        client_for(app) as outsider,
    ):
        assert (await applicant.get("/quota-request", follow_redirects=False)).status_code == 303
        assert (await applicant.get("/api/quota-request")).status_code == 403
        assert (await register(applicant, "applicant@example.test")).status_code == 201
        assert (await applicant.get("/api/admin/quota-requests")).status_code == 404
        assert (await login(reviewer, "admin@example.test")).status_code == 200
        assert (await register(outsider, "outsider@example.test")).status_code == 201
        body = {"source": "github", "github_login": "Valid-Login", "message": "体验申请"}
        for fork_url in (
            "https://example.com/Valid-Login/ZhiMing",
            "https://github.com/other-owner/ZhiMing",
            "https://github.com/Valid-Login/../",
        ):
            invalid = await applicant.post(
                "/api/quota-request", json={**body, "fork_url": fork_url}
            )
            assert invalid.status_code == 422
        body["fork_url"] = "https://github.com/valid-login/renamed-fork/"
        assert (await applicant.post("/api/quota-request", json=body)).status_code == 200
        assert (await outsider.get("/api/quota-request")).json()["request"] is None
        queue = (await reviewer.get("/api/admin/quota-requests?status=pending")).json()
        offer = {"enabled": True, "tokens": rewards.REWARD_TOKENS}
        assert queue["offer"] == (await applicant.get("/api/quota-offer")).json() == offer
        [entry] = queue["items"]
        assert entry["fork_url"] == "https://github.com/valid-login/renamed-fork"
        review = f"/api/admin/quota-requests/{entry['user_id']}/review"
        assert (
            await applicant.post(review, json={"revision": 1, "status": "approved"})
        ).status_code == 404
        assert (await reviewer.post(review, json={"revision": 1, "status": "approved"})).json()[
            "detail"
        ]["code"] == "quota_github_unverified"
        needs_details = {"revision": 1, "status": "needs_details", "reply": "请补充体验模块。"}
        assert (await reviewer.post(review, json=needs_details)).status_code == 200
        status = (await applicant.get("/api/quota-request")).json()
        assert status["request"]["reply"] == needs_details["reply"]
        supplement = {
            "source": "feedback",
            "message": "我在占星页面保存出生地后，希望看到保存成功提示。",
            "revision": status["request"]["revision"],
        }
        for _ in range(2):
            assert (await applicant.post("/api/quota-request", json=supplement)).status_code == 200
        approved = {"revision": 3, "status": "approved", "reply": "谢谢你的反馈！"}
        results = await asyncio.gather(
            reviewer.post(review, json=approved), reviewer.post(review, json=approved)
        )
        assert all(response.status_code == 200 for response in results)
        assert results[0].json() == results[1].json()
        status = (await applicant.get("/api/quota-request")).json()
        assert status["request"]["status"] == "approved"
        assert status["request"]["awarded_tokens"] == rewards.REWARD_TOKENS
        assert status["quota"]["remaining"] == 250_000 + rewards.REWARD_TOKENS
        assert status["offer"] == offer
        assert (await applicant.post("/api/quota-request", json=body)).status_code == 409
        assert (await applicant.get("/api/export")).json()["quota_request"]["reply"] == approved[
            "reply"
        ]


def test_more_than_twenty_grants_in_one_week_still_require_manual_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(rewards, "time", lambda: 1_798_200_000.0)
    accounts = AccountStore(tmp_path / "app.db")
    try:
        requests = rewards.QuotaRequests(accounts)
        for i in range(21):
            user = accounts.create(f"applicant{i}@example.test", "hash")["user_id"]
            pending = requests.submit(
                user, "feedback", "", "体验反馈，建议增加保存成功的提示。", None
            )
            assert pending["status"] == "pending"
            assert accounts.quota(user)["remaining"] == 250_000
            approved = requests.review(user, pending["revision"], "approved", "", "admin", False)
            assert approved["status"] == "approved"
            assert accounts.quota(user)["remaining"] == 250_000 + rewards.REWARD_TOKENS
        assert requests.queue("pending", 0)["counts"] == {"approved": 21}
    finally:
        accounts.close()


def test_rewards_check_duplicate_github_and_pause(tmp_path):
    accounts = AccountStore(tmp_path / "app.db")
    try:
        requests = rewards.QuotaRequests(accounts)
        users = [accounts.create(f"user{i}@example.test", "hash")["user_id"] for i in range(3)]
        requests.submit(users[0], "github", "Example", "", None)
        requests.submit(
            users[1], "github", "EXAMPLE", "", None, fork_url="https://github.com/EXAMPLE/ZhiMing"
        )
        requests.submit(
            users[2], "github", "Another", "", None, fork_url="https://github.com/Another/ZhiMing"
        )
        requests.review(users[0], 1, "approved", "", "admin", True)
        with pytest.raises(AccountError, match="已有到账记录"):
            requests.review(users[1], 1, "approved", "", "admin", True)
        requests.set_enabled(False, "admin")
        with pytest.raises(AccountError, match="请先开放"):
            requests.review(users[2], 1, "approved", "", "admin", True)
        requests.set_enabled(True, "admin")
        accounts.delete(users[0])
        assert requests.get(users[0]) is None
        assert requests.get(users[2])["status"] == "pending"
        assert accounts.quota(users[2])["remaining"] == 250_000
        assert requests.review(users[2], 1, "approved", "", "admin", True)["status"] == "approved"
    finally:
        accounts.close()


def test_existing_star_requests_are_migrated_without_changing_their_status(tmp_path):
    accounts = AccountStore(tmp_path / "app.db")
    try:
        user = accounts.create("existing@example.test", "hash")["user_id"]
        accounts.db.executescript(
            rewards.SCHEMA.replace("  fork_url TEXT NOT NULL DEFAULT '',\n", "")
        )
        with accounts.db:
            accounts.db.execute(
                "INSERT INTO quota_requests"
                "(user_id,source,github_login,message,status,created_at,updated_at)"
                "VALUES(?, 'github', 'StarUser', '', 'pending', 1, 1)",
                (user,),
            )
        requests = rewards.QuotaRequests(accounts)
        assert requests.get(user)["fork_url"] == ""
        assert requests.get(user)["status"] == "pending"
        assert rewards.QuotaRequests(accounts).get(user)["github_login"] == "StarUser"
    finally:
        accounts.close()
