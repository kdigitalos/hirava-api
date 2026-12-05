from sqlalchemy import select

from conftest import post
from test_public_intake import setup_job, submit
from app.modules.recruiting.public_intake import pipeline_table

QUESTIONS = [
    {'id': 'notice01', 'label': 'Notice period in days', 'type': 'number', 'required': True},
    {'id': 'relocate1', 'label': 'Willing to relocate?', 'type': 'yes_no', 'required': True},
    {'id': 'skills01', 'label': 'Which do you use?', 'type': 'multiple_choice', 'options': ['Python', 'SQL', 'React']},
    {'id': 'shift001', 'label': 'Preferred shift', 'type': 'single_choice', 'options': ['Day', 'Night']},
    {'id': 'about001', 'label': 'Why this role?', 'type': 'long_text', 'help_text': 'A few lines'},
]


def job_for(api, path):
    client, _, _, headers = api
    alias = path.split('/')[-2]
    return client.get(f'/api/v1/rms/job-aliases/{alias}', headers=headers['recruiter']).json()


def save(api, job, questions, role='recruiter'):
    client, _, _, headers = api
    return client.put(f"/api/v1/rms/requisitions/{job['id']}/application-questions",
                      json={'expected_version': job['version'], 'questions': questions}, headers=headers[role])


def test_questions_are_shown_validated_and_saved_with_wording(api, monkeypatch):
    client, app, _, headers = api
    path = setup_job(api)
    app.state.settings.aws_bucket_name = 'synthetic-bucket'
    monkeypatch.setattr('app.core.object_storage.upload', lambda *args: None)
    job = job_for(api, path)
    response = save(api, job, QUESTIONS)
    assert response.status_code == 200, response.text
    assert [q['id'] for q in response.json()['job_details']['application_questions']] == [q['id'] for q in QUESTIONS]
    # A stale version is refused so two editors cannot overwrite each other.
    assert save(api, job, []).status_code == 409

    public = client.get(f"/api/v1/careers/jobs/{job['legacy_id']}").json()
    assert [q['label'] for q in public['questions']] == [q['label'] for q in QUESTIONS]

    good = {'q_notice01': '30', 'q_relocate1': 'Yes', 'q_skills01': ['Python', 'SQL'], 'q_shift001': 'Night'}
    for bad in ({'q_notice01': ''}, {'q_notice01': 'thirty'}, {'q_relocate1': 'Maybe'},
                {'q_skills01': ['Python', 'Go']}, {'q_shift001': 'Evening'}, {'q_about001': 'x' * 5001}):
        response = submit(client, path, **{**good, **bad})
        assert response.status_code == 422, bad
    assert submit(client, path, **good).status_code == 200

    with app.state.sessions() as db:
        table = pipeline_table(db)
        row = db.execute(select(table).where(table.c.job_opening_id == job['legacy_id'])).mappings().one()
    answers = {a['id']: a for a in row['questions']}
    assert answers['notice01'] == {'id': 'notice01', 'question': 'Notice period in days', 'type': 'number', 'answer': '30'}
    assert answers['skills01']['answer'] == ['Python', 'SQL'] and answers['about001']['answer'] == ''

    # Renaming a question later keeps the wording the candidate actually answered.
    job = job_for(api, path)
    assert save(api, job, [{**QUESTIONS[0], 'label': 'Notice (days)'}]).status_code == 200
    detail = client.get(f"/api/candidate?id={row['id']}", headers=headers['recruiter']).json()['data']
    assert detail['questions'][0]['question'] == 'Notice period in days'


def test_question_rules_and_access(api):
    path = setup_job(api)
    job = job_for(api, path)
    for bad in ([{**QUESTIONS[2], 'options': ['Python']}], [{**QUESTIONS[1], 'options': ['A', 'B']}],
                [QUESTIONS[0], QUESTIONS[0]], [{**QUESTIONS[0], 'type': 'file'}], [{**QUESTIONS[0], 'id': 'BAD ID'}],
                [{**QUESTIONS[3], 'options': ['Day', 'day']}]):
        assert save(api, job, bad).status_code == 422, bad
    for role in ('employee', 'manager', 'interviewer'):
        assert save(api, job, QUESTIONS, role=role).status_code in (403, 404)
    assert save(api, job, QUESTIONS, role='hr').status_code == 200
    job = job_for(api, path)
    post(api, f"/rms/requisitions/{job['id']}/close", {'reason': 'Filled'}, role='recruiter', status=200)
    assert save(api, job_for(api, path), []).status_code == 409


def test_standard_fields_can_be_hidden_or_required_per_job(api, monkeypatch):
    client, app, _, headers = api
    path = setup_job(api)
    app.state.settings.aws_bucket_name = 'synthetic-bucket'
    monkeypatch.setattr('app.core.object_storage.upload', lambda *args: None)
    job = job_for(api, path)

    # A job without settings shows all six fields, none required (unchanged behaviour for existing jobs).
    public = client.get(f"/api/v1/careers/jobs/{job['legacy_id']}").json()
    assert [(f['key'], f['show'], f['required']) for f in public['standard_fields']] == [
        ('total_experience', True, False), ('notice_period', True, False), ('current_job_title', True, False),
        ('current_company', True, False), ('current_ctc', True, False), ('expected_ctc', True, False),
        ('current_location', True, False), ('location_preference', True, False), ('skills', True, False),
        ('linkedin', True, False), ('referred_by', True, False), ('available_time', True, False),
        ('gender', False, False), ('date_of_birth', False, False)]

    # Invalid settings are refused: unknown field, hidden-but-required.
    for bad in ({'salary': {'show': True}}, {'current_ctc': {'show': False, 'required': True}}):
        response = client.put(f"/api/v1/rms/requisitions/{job['id']}/application-questions",
                              json={'expected_version': job['version'], 'questions': [], 'standard_fields': bad}, headers=headers['recruiter'])
        assert response.status_code == 422, bad

    settings = {'current_ctc': {'show': False, 'required': False}, 'expected_ctc': {'show': False, 'required': False},
                'notice_period': {'show': True, 'required': True}, 'gender': {'show': True, 'required': False},
                'date_of_birth': {'show': True, 'required': False}}
    response = client.put(f"/api/v1/rms/requisitions/{job['id']}/application-questions",
                          json={'expected_version': job['version'], 'questions': [], 'standard_fields': settings}, headers=headers['recruiter'])
    assert response.status_code == 200, response.text
    assert response.json()['job_details']['standard_fields']['notice_period'] == {'show': True, 'required': True}
    shown = {f['key']: f for f in client.get(f"/api/v1/careers/jobs/{job['legacy_id']}").json()['standard_fields']}
    assert not shown['current_ctc']['show'] and shown['notice_period']['required'] and shown['total_experience']['show']

    # Saving questions without standard_fields keeps the settings.
    job = job_for(api, path)
    assert client.put(f"/api/v1/rms/requisitions/{job['id']}/application-questions",
                      json={'expected_version': job['version'], 'questions': QUESTIONS[:1]}, headers=headers['recruiter']).status_code == 200
    assert job_for(api, path)['job_details']['standard_fields']['notice_period']['required'] is True

    # Required field missing -> refused; hidden fields are ignored even if posted.
    assert submit(client, path, q_notice01='15').status_code == 422
    for bad in ({'gender': 'Robot'}, {'date_of_birth': '2030-01-01'}, {'date_of_birth': 'yesterday'}):
        assert submit(client, path, q_notice01='15', notice_period='30', **bad).status_code == 422, bad
    assert submit(client, path, q_notice01='15', notice_period='30', current_ctc='900000', total_experience='4',
                  gender='Female', date_of_birth='1995-04-12', current_company='Acme', linkedin='https://linkedin.com/in/x').status_code == 200
    with app.state.sessions() as db:
        table = pipeline_table(db)
        row = db.execute(select(table).where(table.c.job_opening_id == job['legacy_id'])).mappings().one()
    names = {f['name']: f['value'] for f in row['object'] if isinstance(f, dict)}
    assert names.get('noticePeriod') == '30' and names.get('totalExperience') == '4' and 'currentCTC' not in names
    assert names.get('gender') == 'Female' and names.get('dateOfBirth') == '1995-04-12' and names.get('currentCompany') == 'Acme'


def test_recruiter_is_told_about_each_new_applicant(api, monkeypatch):
    client, app, _, headers = api
    path = setup_job(api)
    app.state.settings.aws_bucket_name = 'synthetic-bucket'
    monkeypatch.setattr('app.core.object_storage.upload', lambda *args: None)
    assert submit(client, path).status_code == 200
    inbox = client.get('/api/v1/notification-inbox', headers=headers['recruiter']).json()
    assert any('applied for' in item['message'] for item in inbox['items'])
