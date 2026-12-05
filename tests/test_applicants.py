from conftest import position, post
from test_public_intake import submit
from app.agents.applicant_match import evaluate
from app.modules.recruiting.public_intake import pipeline_table

DETAILS = {'location': 'Hyderabad', 'experience_years': 5, 'notice_period': '30 days', 'salary_max': '2000000',
           'currency': 'INR', 'required_skills': ['Java', 'Spring Boot', 'AWS']}


def published(api, details=DETAILS):
    _, app, _, _ = api
    with app.state.sessions() as db:
        pipeline_table(db).create(db.bind, checkfirst=True)
    job = post(api, '/rms/requisitions', {'position_id': position(api)['id'], 'title': 'Java developer',
        'description': 'Build Java and Spring Boot services on AWS.', 'job_details': details}, role='recruiter')
    post(api, f"/rms/requisitions/{job['id']}/submit", role='recruiter', status=200)
    post(api, f"/rms/requisitions/{job['id']}/approve", {'reason': 'Approved'}, role='hr', status=200)
    post(api, f"/rms/requisitions/{job['id']}/publish", role='recruiter', status=200)
    return job['legacy_id']


def apply(api, alias, email, profile_skills, **standard):
    client, app, _, _ = api
    assert submit(client, f'/api/v1/careers/jobs/{alias}/apply', email=email, name=f'TEST {email.split("@")[0]}', **standard).status_code == 200
    with app.state.sessions.begin() as db:
        table = pipeline_table(db)
        row = db.execute(table.select().where(table.c.job_opening_id == alias).order_by(table.c.id.desc())).mappings().first()
        if profile_skills is not None:
            db.execute(table.update().where(table.c.id == row['id']).values(
                object=[*row['object'], {'name': 'skills', 'label': 'Skills', 'value': profile_skills}]))
        return row['id']


def test_ranked_applicants_filters_detail_and_hold(api, monkeypatch):
    client, app, _, headers = api
    app.state.settings.aws_bucket_name = 'synthetic-bucket'
    monkeypatch.setattr('app.core.object_storage.upload', lambda *args: None)
    alias = published(api)
    strong = apply(api, alias, 'strong@example.com', 'Java, Spring Boot, AWS, Docker', total_experience='6.8',
                   current_location='Hyderabad, Telangana', notice_period='30', current_ctc='1800000', expected_ctc='2200000')
    weak = apply(api, alias, 'weak@example.com', 'React, Node.js', total_experience='2', current_location='Pune', notice_period='90')
    typed = apply(api, alias, 'typed@example.com', None, skills='Java, AWS')
    bare = apply(api, alias, 'bare@example.com', '')
    assert submit(client, f'/api/v1/careers/jobs/{alias}/apply', email='bad@example.com', notice_period='soon').status_code == 422

    url = f'/api/v1/rms/jobs/{alias}/applicants'
    body = client.get(url, headers=headers['recruiter']).json()
    assert body['counts']['applicants'] == 4 and body['job']['title'] == 'Java developer'
    ids = [item['id'] for item in body['items']]
    assert ids[0] == strong and ids.index(weak) < ids.index(bare)  # Unscored applicants sort last.
    top = body['items'][0]
    assert top['experience_years'] == 6.8 and top['notice_days'] == 30 and top['score'] >= 80
    assert [s['status'] for s in top['skills']] == ['matched', 'matched', 'matched']

    assert [i['id'] for i in client.get(url, params={'tab': 'matched'}, headers=headers['hr']).json()['items']] == [strong]
    assert [i['id'] for i in client.get(url, params={'min_experience': 5}, headers=headers['hr']).json()['items']] == [strong]
    assert [i['id'] for i in client.get(url, params={'location': 'pune'}, headers=headers['hr']).json()['items']] == [weak]
    assert [i['id'] for i in client.get(url, params={'max_notice': 30}, headers=headers['hr']).json()['items']] == [strong]
    assert client.get(url, params={'q': 'react'}, headers=headers['hr']).json()['total'] == 1
    typed_skills = client.get(f'{url}/{typed}', headers=headers['hr']).json()['skills']
    assert [s['status'] for s in typed_skills] == ['matched', 'missing', 'matched']  # Skills typed on the apply form.

    detail = client.get(f'{url}/{strong}', headers=headers['recruiter']).json()
    parts = {p['key']: p['score'] for p in detail['breakdown']}
    assert parts['experience'] == 100 and parts['location'] == 100 and parts['notice'] == 100
    assert parts['compensation'] < 100 and parts['requirements'] is None  # No AI assessment yet.
    assert any('above budget' in gap for gap in detail['gaps'])
    assert 'recruiter' in detail['recommendation']['notice']
    assert detail['facts']['expected_ctc'] == 2200000

    assert client.put(f'/api/candidate?id={weak}', json={'status': 'On hold'}, headers=headers['recruiter']).status_code == 200
    body = client.get(url, params={'tab': 'on_hold'}, headers=headers['recruiter']).json()
    assert body['counts']['on_hold'] == 1 and [i['id'] for i in body['items']] == [weak]

    for role in ('employee', 'manager', 'interviewer'):
        assert client.get(url, headers=headers[role]).status_code == 403
    assert client.get(f'{url}/999999', headers=headers['recruiter']).status_code == 404


def test_ai_evidence_feeds_skills_and_requirements():
    class Job:
        description = 'Java services'
        job_details = {'required_skills': ['Java', 'Kubernetes']}
    row = {'object': [{'name': 'firstName', 'value': 'TEST'}, {'name': 'skills', 'value': 'Java'}]}
    result = {'jd_evidence_score': 50.0,
              'criteria': [{'id': 'c1', 'description': 'Experience running Kubernetes clusters'}],
              'findings': [{'criterion_id': 'c1', 'status': 'partially_evidenced'}],
              'employment_history': {'entries': [{'start_date': '2019-01', 'end_date': '2024-01'}]}}
    match = evaluate(Job, row, result)
    assert [c['status'] for c in match['skills']] == ['matched', 'partial']
    assert {p['key']: p['score'] for p in match['breakdown']}['requirements'] == 50
    assert match['facts']['experience_years'] == 5.0 and match['facts']['experience_source'] == 'resume'
    empty = evaluate(Job, {'object': []})
    assert empty['score'] is None and empty['skills'] == [] and 'Skills match' in empty['not_scored']
