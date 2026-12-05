from conftest import get, position, post


def test_job_approval_notifies_approvers_and_requester(api):
    req = post(api, "/rms/requisitions", {"position_id": position(api)["id"], "title": "Data Engineer",
                                          "description": "Synthetic vacancy"}, role="recruiter")
    post(api, f"/rms/requisitions/{req['id']}/submit", role="recruiter", status=200)
    assert any("'Data Engineer' is waiting for your approval" in item["message"]
               for item in get(api, "/notification-inbox", role="hr")["items"])
    post(api, f"/rms/requisitions/{req['id']}/approve", {"reason": "Headcount approved"}, role="hr", status=200)
    assert any("'Data Engineer' was approved" in item["message"]
               for item in get(api, "/notification-inbox", role="recruiter")["items"])
