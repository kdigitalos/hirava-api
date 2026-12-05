from app.data.imported import table
from app.modules.workforce.imported_probation import DEFAULTS
from app.modules.workforce.imported_organization import update
from test_imported_leave_attendance import setup_people


def test_probation_independent_review_extension_confirmation_and_policy(api):
    client, app, _, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('Department', 'JobTitle', 'Branch', 'ProbationRecord', 'ProbationPolicySettings', 'ExitRequest'):
            table(db, model).create(db.bind)
    body = {'employeeId': people['hr']['id'], 'reportingManager': 'Synthetic manager', 'joiningDate': '2026-01-01', 'probationStart': '2026-01-01', 'probationEnd': '2026-01-31'}
    assert client.post('/api/probation-records', json={**body, 'status': 'CONFIRMED'}, headers=headers['hr']).status_code == 403
    response = client.post('/api/probation-records', json=body, headers=headers['admin'])
    assert response.status_code == 201, response.text
    url = '/api/probation-records/' + response.json()['id']
    assert client.post('/api/probation-records', json=body, headers=headers['admin']).status_code == 409
    assert client.patch(url, json={'action': 'confirm'}, headers=headers['hr']).status_code == 403
    response = client.patch(url, json={'action': 'extend', 'monthsAdded': 1, 'note': 'Synthetic extension', 'notifyEmployee': False}, headers=headers['admin'])
    assert response.status_code == 200, response.text
    assert response.json()['probationEnd'] == '28 Feb 2026'
    assert response.json()['extensions'] == 1
    review = {'action': 'add-review', 'title': 'Final Review', 'description': 'Synthetic evidence', 'performanceRating': 4, 'attendanceRating': 'Good', 'skills': ['Python'], 'recommendation': 'CONFIRM', 'recommendationReason': 'Met every goal', 'reviewedBy': 'Spoofed reviewer'}
    response = client.patch(url, json=review, headers=headers['admin'])
    assert response.status_code == 200, response.text
    assert response.json()['status'] != 'Confirmed'
    assert response.json()['reviews'][0]['reviewedBy'] == 'admin'
    assert next(step for step in response.json()['timeline'] if step['label'] == 'Mid Review')['state'] != 'completed'
    response = client.patch(url, json={'action': 'confirm'}, headers=headers['admin'])
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'Confirmed'
    assert client.patch(url, json=review, headers=headers['admin']).status_code == 409
    assert client.get('/api/probation-records/filter-options', headers=headers['hr']).status_code == 200
    assert client.get('/api/probation-records', headers=headers['employee']).status_code == 403
    settings = client.get('/api/probation-settings', headers=headers['hr']).json()
    assert settings['updatedAt'] is None
    payload = {key: value for key, value in DEFAULTS.items() if key != 'id'}
    response = client.put('/api/probation-settings', json={**payload, 'maxExtensions': 3}, headers=headers['hr'])
    assert response.status_code == 200, response.text
    assert client.get('/api/probation-settings', headers=headers['hr']).json()['maxExtensions'] == 3


def test_terminating_probation_opens_an_exit_that_another_approver_decides(api):
    client, app, users, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('Department', 'JobTitle', 'Branch', 'ProbationRecord', 'ExitRequest', 'FnfSettlement', 'OrganizationCompanyProfile'):
            table(db, model).create(db.bind)
    body = {'employeeId': people['employee']['id'], 'reportingManager': 'Synthetic manager', 'joiningDate': '2026-01-01', 'probationStart': '2026-01-01', 'probationEnd': '2026-01-31'}
    url = '/api/probation-records/' + client.post('/api/probation-records', json=body, headers=headers['admin']).json()['id']
    # A short probation keeps its final review well after the mid review.
    timeline = {step['label']: step['date'] for step in client.get(url, headers=headers['hr']).json()['timeline']}
    assert timeline['Mid Review'] == '16 Jan 2026' and timeline['Final Review'] == '23 Jan 2026'
    terminate = {'action': 'terminate', 'note': 'Did not meet the role expectations', 'lastWorkingDate': '2099-01-31'}
    assert client.patch(url, json={**terminate, 'note': ''}, headers=headers['hr']).status_code == 422
    assert client.patch(url, json={**terminate, 'lastWorkingDate': '2020-01-01'}, headers=headers['hr']).status_code == 422
    response = client.patch(url, json=terminate, headers=headers['hr'])
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['status'] == 'Termination in progress' and data['termination']['lastWorkingDate'] == '31 Jan 2099'
    exit_url = '/api/exit-requests/' + data['termination']['exitId']
    exit_row = client.get(exit_url, headers=headers['hr']).json()
    assert exit_row['exitType'] == 'Probation Termination' and exit_row['status'] == 'PENDING'
    assert client.patch(url, json={'action': 'confirm'}, headers=headers['admin']).status_code == 409
    assert client.patch(url, json=terminate, headers=headers['admin']).status_code == 409
    # Rejecting the exit puts the probation back, so it can be confirmed or extended instead.
    assert client.patch(exit_url, json={'status': 'REJECTED'}, headers=headers['admin']).status_code == 200
    assert client.get(url, headers=headers['hr']).json()['status'] != 'Termination in progress'
    exit_url = '/api/exit-requests/' + client.patch(url, json=terminate, headers=headers['hr']).json()['termination']['exitId']
    # HR filed it, so a different approver decides; there is no manager acceptance step for a termination.
    assert client.patch(exit_url, json={'status': 'APPROVED'}, headers=headers['hr']).status_code == 403
    assert client.patch(exit_url, json={'status': 'APPROVED'}, headers=headers['admin']).status_code == 200
    assert client.get(url, headers=headers['hr']).json()['termination']['exitStatus'] == 'APPROVED'


def probation_setup(api, start, end):
    client, app, _, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('Department', 'JobTitle', 'Branch', 'ProbationRecord', 'ProbationPolicySettings', 'ExitRequest', 'FnfSettlement', 'OrganizationCompanyProfile'):
            table(db, model).create(db.bind)
    body = {'employeeId': people['employee']['id'], 'reportingManager': 'Synthetic manager', 'joiningDate': start, 'probationStart': start, 'probationEnd': end}
    response = client.post('/api/probation-records', json=body, headers=headers['admin'])
    assert response.status_code == 201, response.text
    return people, '/api/probation-records/' + response.json()['id']


def test_extensions_stop_at_the_policy_limit(api):
    client, _, _, headers = api
    _, url = probation_setup(api, '2026-01-01', '2026-03-31')
    extend = {'action': 'extend', 'monthsAdded': 1, 'note': 'Synthetic extension', 'notifyEmployee': False}
    assert client.patch(url, json=extend, headers=headers['admin']).status_code == 200
    response = client.patch(url, json=extend, headers=headers['admin'])
    assert response.status_code == 200 and response.json()['maxExtensions'] == 2
    third = client.patch(url, json=extend, headers=headers['admin'])
    assert third.status_code == 409 and 'at most 2 times' in third.json()['detail']


def test_manager_reviews_their_report_and_reminders_go_out_once(api):
    from datetime import timedelta
    from app.core.business_time import company_today
    from test_exit_controls import notifications
    client, app, users, headers = api
    with app.state.sessions() as db:
        today = company_today(db)
    # Ends in five days: both reviews are due and HR gets the 7-day reminder.
    _, url = probation_setup(api, (today - timedelta(days=85)).isoformat(), (today + timedelta(days=5)).isoformat())
    team = client.get('/api/probation-records/team', headers=headers['manager'])
    assert team.status_code == 200, team.text
    assert [(row['nextReview']['title'], row['nextReview']['overdue']) for row in team.json()] == [('Mid Review', True)]
    assert client.get('/api/probation-records/team', headers=headers['employee']).json() == []
    manager_messages = [m for m in notifications(app, users['manager']) if 'probation is due' in m]
    assert len(manager_messages) == 2
    hr_messages = [m for m in notifications(app, users['hr']) if '7-day reminder' in m]
    assert len(hr_messages) == 1
    client.get('/api/probation-records/team', headers=headers['manager'])
    client.get('/api/probation-records', headers=headers['hr'])
    assert len([m for m in notifications(app, users['manager']) if 'probation is due' in m]) == 2
    assert len([m for m in notifications(app, users['hr']) if '7-day reminder' in m]) == 1

    review_url = url + '/manager-review'
    review = {'title': 'Mid Review', 'description': 'Learning fast, needs more ownership', 'performanceRating': 3,
              'attendanceRating': 'Good', 'skills': ['Teamwork'], 'recommendation': 'EXTEND', 'recommendationReason': 'Needs to own a feature end to end'}
    assert client.post(review_url, json={**review, 'recommendationReason': ''}, headers=headers['manager']).status_code == 422
    assert client.post(review_url, json=review, headers=headers['employee']).status_code == 403
    response = client.post(review_url, json=review, headers=headers['manager'])
    assert response.status_code == 200, response.text
    assert response.json()['nextReview']['title'] == 'Final Review'
    assert response.json()['reviews'][0]['reviewedBy'] == 'Synthetic manager'
    assert client.post(review_url, json=review, headers=headers['manager']).status_code == 409
    assert any('recommends an extension' in m for m in notifications(app, users['hr']))
    detail = client.get(url, headers=headers['hr']).json()
    assert next(step for step in detail['timeline'] if step['label'] == 'Mid Review')['state'] == 'completed'


def test_termination_is_announced_on_approval_with_a_letter(api):
    from test_exit_controls import notifications
    client, app, users, headers = api
    _, url = probation_setup(api, '2026-01-01', '2026-03-31')
    exit_id = client.patch(url, json={'action': 'terminate', 'note': 'Synthetic reason', 'lastWorkingDate': '2099-01-31'},
                           headers=headers['hr']).json()['termination']['exitId']
    assert not any('exit' in m.lower() or 'employment' in m.lower() for m in notifications(app, users['employee']))
    assert any('HR has started an exit for' in m for m in notifications(app, users['manager']))
    blocked = client.post(f'/api/offboarding/exits/{exit_id}/manager-acceptance', json={'note': 'Fine by me'}, headers=headers['manager'])
    assert blocked.status_code == 409
    assert client.get(f'/api/offboarding/exits/{exit_id}/letters/termination', headers=headers['hr']).status_code == 409
    assert client.patch(f'/api/exit-requests/{exit_id}', json={'status': 'APPROVED'}, headers=headers['admin']).status_code == 200
    assert any('Your employment ends on 31 Jan 2099' in m for m in notifications(app, users['employee']))
    detail = client.get(f'/api/offboarding/exits/{exit_id}', headers=headers['hr']).json()
    assert detail['terminationLetterAvailable'] is True and detail['lettersAvailable'] is False
    letter = client.get(f'/api/offboarding/exits/{exit_id}/letters/termination', headers=headers['hr'])
    assert letter.status_code == 200 and letter.content.startswith(b'%PDF')
    assert client.get(f'/api/offboarding/exits/{exit_id}/letters/termination', headers=headers['employee']).status_code == 403


def test_employee_sees_only_their_own_open_probation(api):
    client, _, _, headers = api
    _, url = probation_setup(api, '2026-01-01', '2026-03-31')
    mine = client.get('/api/probation-records/mine', headers=headers['employee']).json()
    assert mine['probationEnd'] == '31 Mar 2026' and mine['reviews'] == [] and mine['overallPercent'] is None
    client.patch(url, json={'action': 'extend', 'monthsAdded': 1, 'note': 'More time to finish onboarding projects', 'notifyEmployee': True}, headers=headers['hr'])
    hr_review = {'action': 'add-review', 'title': 'HR check-in', 'description': 'Manager says steady progress', 'performanceRating': 7,
                 'attendanceRating': 'Good', 'skills': ['Teamwork'], 'recommendation': 'EXTEND', 'hrComments': 'Good attendance'}
    assert client.patch(url, json=hr_review, headers=headers['hr']).status_code == 422
    assert client.patch(url, json={**hr_review, 'recommendationReason': 'Still learning the codebase'}, headers=headers['hr']).status_code == 200
    client.post(url + '/manager-review', json={'title': 'Mid Review', 'description': 'Strong delivery', 'performanceRating': 9,
                'attendanceRating': 'Excellent', 'skills': ['Technical'], 'recommendation': 'CONFIRM', 'recommendationReason': 'Shipped two features'}, headers=headers['manager'])
    mine = client.get('/api/probation-records/mine', headers=headers['employee']).json()
    by_title = {item['title']: item for item in mine['reviews']}
    assert by_title['HR check-in']['hrComments'] == 'Good attendance' and by_title['HR check-in']['managerComments'] == 'Manager says steady progress'
    assert by_title['HR check-in']['recommendationReason'] == 'Still learning the codebase'
    assert by_title['Mid Review']['hrComments'] is None and by_title['Mid Review']['recommendationReason'] == 'Shipped two features'
    assert by_title['Mid Review']['managerComments'] == 'Strong delivery' and by_title['Mid Review']['percent'] == 90 and by_title['HR check-in']['percent'] == 70
    assert mine['overallPercent'] == 80 and mine['guide'] == 'CONFIRM' and mine['extended'] is True
    assert mine['hrNotes'][0]['note'] == 'More time to finish onboarding projects'
    assert client.get('/api/probation-records/mine', headers=headers['manager']).json() is None
    client.patch(url, json={'action': 'terminate', 'note': 'Synthetic reason', 'lastWorkingDate': '2099-01-31'}, headers=headers['hr'])
    assert client.get('/api/probation-records/mine', headers=headers['employee']).json() is None


def test_directory_probation_and_profile_show_one_manager_and_the_open_probation(api):
    client, app, _, headers = api
    people, url = probation_setup(api, '2026-01-01', '2026-12-31')
    with app.state.sessions.begin() as db:
        # "Other" has no org-chart manager, only a typed one, and is put on probation by hand while still ACTIVE.
        update(db, 'Employee', people['other']['id'], {'employeeDetails': {'manager': 'Typed Lead'}})
    body = {'employeeId': people['other']['id'], 'reportingManager': 'Name typed on the record', 'joiningDate': '2026-01-01', 'probationStart': '2026-01-01', 'probationEnd': '2026-12-31'}
    other_url = '/api/probation-records/' + client.post('/api/probation-records', json=body, headers=headers['admin']).json()['id']
    listed = {row['id']: row for row in client.get('/api/employees', headers=headers['hr']).json()}
    assert (listed[people['employee']['id']]['managerName'], listed[people['employee']['id']]['onProbation']) == ('Synthetic manager', True)
    assert (listed[people['other']['id']]['managerName'], listed[people['other']['id']]['onProbation']) == ('Typed Lead', True)
    assert (listed[people['hr']['id']]['managerName'], listed[people['hr']['id']]['onProbation']) == (None, False)
    # The probation page names the same managers as the directory.
    assert client.get(url, headers=headers['admin']).json()['reportingManager'] == 'Synthetic manager'
    assert client.get(other_url, headers=headers['admin']).json()['reportingManager'] == 'Typed Lead'
    assert client.get(f"/api/employees/{people['other']['id']}/job-details", headers=headers['admin']).json()['work']['statusLabel'] == 'Probation'
    assert client.patch(other_url, json={'action': 'confirm'}, headers=headers['admin']).status_code == 200
    listed = {row['id']: row for row in client.get('/api/employees', headers=headers['hr']).json()}
    assert listed[people['other']['id']]['onProbation'] is False
