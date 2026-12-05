"""Interview rounds configured per job, and AI video interview recordings."""
from app.modules.recruiting.pipeline_interviews import interview_table
from test_application_questions import job_for
from test_public_intake import setup_job
from test_voice_interview import ROOT, setup_voice

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64


def save_rounds(api, job, rounds, role="recruiter"):
    client, _, _, headers = api
    return client.put(f"/api/v1/rms/requisitions/{job['id']}/interview-rounds",
                      json={"expected_version": job["version"], "rounds": rounds}, headers=headers[role])


def interview_for(api, alias):
    client, app, _, headers = api
    with app.state.sessions() as db:
        for schedule in (False, True):
            table = interview_table(db, schedule)
            table.create(db.bind, checkfirst=True)
        from app.modules.recruiting.pipeline_feedback import feedback_table
        feedback_table(db).create(db.bind, checkfirst=True)
    recruiter = headers["recruiter"]
    person = client.post("/api/candidate", headers=recruiter, json={"jobOpeningId": alias,
        "object": [{"name": "firstName", "value": "Rounds"}]}).json()["data"]
    body = {"jobId": alias, "candidateId": person["id"], "companyName": "Synthetic", "interviewDate": "2026-11-10"}
    response = client.post("/api/interview", headers=recruiter, json=body)
    assert response.status_code == 201, response.text
    return person, response.json()["data"], body


def test_rounds_are_validated_saved_and_shared(api):
    client, _, _, headers = api
    path = setup_job(api)
    alias = int(path.split("/")[-2])
    job = job_for(api, path)
    for bad in ([], [{"type": "skype"}], [{"type": "video", "name": "x" * 81}],
                [{"type": "video"}] * 5, [{"type": "video", "extra": 1}]):
        assert save_rounds(api, job, bad).status_code == 422, bad
    for role in ("employee", "manager", "interviewer"):
        assert save_rounds(api, job, [{"type": "video"}], role=role).status_code in (403, 404)
    rounds = [{"type": "ai_video", "name": "AI screening"}, {"type": "face_to_face", "name": "HR"}]
    response = save_rounds(api, job, rounds)
    assert response.status_code == 200, response.text
    assert response.json()["job_details"]["interview_rounds"] == rounds
    assert save_rounds(api, job, rounds).status_code == 409   # stale version is refused

    person, parent, body = interview_for(api, alias)
    detail = client.get(f"/api/candidate?id={person['id']}", headers=headers["recruiter"]).json()["data"]
    assert [r["type"] for r in detail["interviewRounds"]] == ["ai_video", "face_to_face"]
    assert detail["interviewRounds"][0]["ai"] is True and detail["interviewRounds"][0]["level"] == 1
    interview = client.get(f"/api/interview?id={parent['id']}", headers=headers["recruiter"]).json()["data"]
    assert len(interview["interviewRounds"]) == 2
    listed = client.get("/api/jobOpenings/interview", headers=headers["recruiter"]).json()["data"]
    assert any(len(row["interviewRounds"]) == 2 for row in listed)

    # Two rounds: L2 can be scheduled, L3 cannot.
    slot = {"jobId": alias, "candidateId": person["id"], "interviewDate": "2026-11-11", "interviewId": parent["id"]}
    assert client.post("/api/interviewSchedule", json=slot, headers=headers["recruiter"]).status_code == 201
    refused = client.post("/api/interviewSchedule", json=slot, headers=headers["recruiter"])
    assert refused.status_code == 409 and "2 interview rounds" in refused.json()["detail"]
    # A candidate has reached L2, so the job cannot drop to one round.
    job = job_for(api, path)
    assert save_rounds(api, job, [{"type": "video"}]).status_code == 409
    assert save_rounds(api, job, rounds + [{"type": "tr1"}]).status_code == 200


def test_jobs_without_rounds_keep_the_classic_four_stages(api):
    client, _, _, headers = api
    alias = int(setup_job(api).split("/")[-2])
    person, parent, _ = interview_for(api, alias)
    detail = client.get(f"/api/candidate?id={person['id']}", headers=headers["recruiter"]).json()["data"]
    assert [r["name"] for r in detail["interviewRounds"]] == ["Telephonic screening", "Technical interview", "HR round", "Hiring decision"]
    assert all(r["configured"] is False for r in detail["interviewRounds"])
    slot = {"jobId": alias, "candidateId": person["id"], "interviewDate": "2026-11-11", "interviewId": parent["id"]}
    for _ in range(3):
        assert client.post("/api/interviewSchedule", json=slot, headers=headers["recruiter"]).status_code == 201


def test_ai_video_recording_upload_and_playback(api, monkeypatch):
    client, app, _, headers = api
    parent, person, invite, token, body = setup_voice(api)
    app.state.settings.aws_bucket_name = "synthetic-bucket"
    stored = {}
    monkeypatch.setattr("app.core.object_storage.upload", lambda settings, key, file: stored.update({key: file.read()}))
    # Before consent nothing can be uploaded, and only real video is accepted.
    before = client.post(ROOT + "/public/recording", headers={**token, "content-type": "video/webm"}, content=WEBM)
    assert before.status_code == 409
    client.post(ROOT + "/public/start", headers=token, json={"consent": True})
    for kind, data in (("video/webm", b"not a video"), ("text/plain", WEBM), ("video/mp4", WEBM)):
        assert client.post(ROOT + "/public/recording", headers={**token, "content-type": kind}, content=data).status_code == 415
    assert client.post(ROOT + "/public/recording", headers={"content-type": "video/webm"}, content=WEBM).status_code == 404
    saved = client.post(ROOT + "/public/recording", headers={**token, "content-type": "video/webm"}, content=WEBM)
    assert saved.status_code == 200, saved.text
    assert list(stored) == [f"voice-interviews/{invite['id']}/recording.webm"]
    assert client.post(ROOT + "/public/recording", headers={**token, "content-type": "video/mp4"}, content=MP4).status_code == 200

    class Body:
        def iter_chunks(self, size):
            yield WEBM
    monkeypatch.setattr("app.agents.interview_recording.find_recording",
                        lambda settings, session_id: (f"voice-interviews/{session_id}/recording.webm", "video/webm", len(WEBM)))
    monkeypatch.setattr("app.core.object_storage.download", lambda settings, key: Body())
    status = client.get(f"{ROOT}/sessions/{invite['id']}/recording/status", headers=headers["recruiter"])
    assert status.json() == {"available": True, "bytes": len(WEBM)}
    played = client.get(f"{ROOT}/sessions/{invite['id']}/recording", headers=headers["recruiter"])
    assert played.status_code == 200 and played.content == WEBM and played.headers["content-type"] == "video/webm"
    assert client.get(f"{ROOT}/sessions/{invite['id']}/recording", headers=headers["employee"]).status_code == 403
    assert client.get(f"{ROOT}/sessions/{invite['id']}/recording").status_code == 401
