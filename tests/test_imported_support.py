from app.data.imported import table
from app.modules.workforce.imported_organization import update
from test_imported_leave_attendance import setup_people


def test_helpdesk_ownership_labels_assignment_and_resolution(api):
    client, app, _, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('SupportTicket', 'Department'):
            table(db, model).create(db.bind)
    body = {'title': 'Synthetic ticket', 'description': 'Synthetic description', 'category': 'IT', 'priority': 'High'}
    response = client.post('/api/support-tickets', json=body, headers=headers['employee'])
    assert response.status_code == 201, response.text
    id = response.json()['rowId']
    assert response.json()['id'] == 'TKT-001'
    assert client.get('/api/support-tickets', headers=headers['manager']).json()['items'] == []
    assert client.get('/api/ask-me/tickets', headers=headers['employee']).status_code == 403
    assert len(client.get('/api/ask-me/tickets?scope=mine', headers=headers['employee']).json()['tickets']) == 1
    path = '/api/admin/support-tickets/by-id/' + id
    assert client.patch(path, json={'status': 'Resolved'}, headers=headers['employee']).status_code == 403
    response = client.patch(path, json={'assignedToEmployeeId': people['manager']['id'], 'status': 'Resolved'}, headers=headers['hr'])
    assert response.status_code == 200, response.text
    resolved = response.json()['resolvedAt']
    assert resolved
    assert client.get('/api/support-tickets', headers=headers['manager']).json()['items'][0]['status'] == 'Resolved'
    response = client.patch('/api/ask-me/tickets/by-id/' + id, json={'status': 'CLOSED'}, headers=headers['hr'])
    assert response.status_code == 200, response.text
    assert client.get(path, headers=headers['hr']).json()['resolvedAt'] == resolved
    assert client.get('/api/admin/support-tickets/stats', headers=headers['hr']).json()['closed'] == 1
    # Existing title-case rows remain visible under normalized filters.
    with app.state.sessions.begin() as db:
        update(db, 'SupportTicket', id, {'status': 'Closed', 'priority': 'High'})
    assert len(client.get('/api/admin/support-tickets?status=Closed&priority=High', headers=headers['hr']).json()['items']) == 1
    assert client.patch(path, json={'status': 'Open'}, headers=headers['hr']).json()['resolvedAt'] is None
    request = {'employeeId': people['other']['id'], 'subject': 'Other ticket', 'description': 'Synthetic', 'category': 'HR', 'priority': 'LOW'}
    assert client.post('/api/ask-me/tickets', json=request, headers=headers['employee']).status_code == 403
    assert client.post('/api/ask-me/tickets', json=request, headers=headers['hr']).status_code == 201
    assert client.get('/api/ask-me/tickets/agents', headers=headers['employee']).status_code == 403
    assert client.get('/api/ask-me/tickets/agents', headers=headers['hr']).status_code == 200
    assert client.delete('/api/ask-me/tickets/by-id/' + id, headers=headers['employee']).status_code == 403
    assert client.delete('/api/ask-me/tickets/by-id/' + id, headers=headers['hr']).status_code == 204


def test_employee_ticket_category_labels_are_stored_as_codes(api):
    client, app, _, headers = api
    setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('SupportTicket', 'Department'):
            table(db, model).create(db.bind, checkfirst=True)
    created = client.post('/api/support-tickets', json={'title': 'Payslip', 'description': 'Synthetic', 'category': 'Payroll', 'priority': 'Low'},
                          headers=headers['employee']).json()
    assert created['category'] == 'Payroll'
    detail = client.get('/api/ask-me/tickets/by-id/' + created['rowId'], headers=headers['hr']).json()['ticket']
    assert detail['category'] == 'PAYROLL'
    # Rows saved earlier with a display name still open with the right code.
    with app.state.sessions.begin() as db:
        update(db, 'SupportTicket', created['rowId'], {'category': 'IT Support'})
    assert client.get('/api/ask-me/tickets/by-id/' + created['rowId'], headers=headers['hr']).json()['ticket']['category'] == 'IT'
    assert len(client.get('/api/ask-me/tickets?category=IT', headers=headers['hr']).json()['tickets']) == 1


def test_employee_is_notified_when_their_ticket_is_resolved(api):
    client, app, _, headers = api
    setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('SupportTicket', 'Department'):
            table(db, model).create(db.bind)
    body = {'title': 'Bank change', 'description': 'Update my salary account', 'category': 'Payroll', 'priority': 'Medium'}
    id = client.post('/api/support-tickets', json=body, headers=headers['employee']).json()['rowId']
    assert client.patch('/api/admin/support-tickets/by-id/' + id, json={'status': 'Resolved'}, headers=headers['hr']).status_code == 200
    inbox = client.get('/api/v1/notification-inbox', headers=headers['employee']).json()
    assert any('TKT-001 is now resolved' in item['message'] for item in inbox['items'])


def test_ticket_conversation_with_internal_notes(api):
    client, app, _, headers = api
    setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('SupportTicket', 'Department'):
            table(db, model).create(db.bind)
    body = {'title': 'Payslip missing', 'description': 'October payslip is not visible', 'category': 'Payroll', 'priority': 'Medium'}
    id = client.post('/api/support-tickets', json=body, headers=headers['employee']).json()['rowId']
    url = f'/api/support-tickets/{id}/messages'
    assert client.post(url, json={'body': 'Checking with payroll'}, headers=headers['manager']).status_code == 404
    assert client.post(url, json={'body': 'Secret', 'internal': True}, headers=headers['employee']).status_code == 403
    assert client.post(url, json={'body': 'Payroll run was late; will republish today.', 'internal': True}, headers=headers['hr']).status_code == 201
    assert client.post(url, json={'body': 'We are republishing it today.'}, headers=headers['hr']).status_code == 201
    assert [m['body'] for m in client.get(url, headers=headers['employee']).json()['items']] == ['We are republishing it today.']
    assert len(client.get(url, headers=headers['hr']).json()['items']) == 2
    inbox = lambda role: [item['message'] for item in client.get('/api/v1/notification-inbox', headers=headers[role]).json()['items']]
    assert any('New reply on your helpdesk ticket TKT-001' in message for message in inbox('employee'))
    # Replying to a resolved ticket reopens it and tells the helpdesk.
    client.patch('/api/admin/support-tickets/by-id/' + id, json={'status': 'Resolved'}, headers=headers['hr'])
    assert client.post(url, json={'body': 'Still not visible for me.'}, headers=headers['employee']).status_code == 201
    assert client.get('/api/admin/support-tickets/by-id/' + id, headers=headers['hr']).json()['status'] == 'OPEN'
    assert any('replied on helpdesk ticket TKT-001' in message for message in inbox('hr'))
    client.patch('/api/admin/support-tickets/by-id/' + id, json={'status': 'Closed'}, headers=headers['hr'])
    assert client.post(url, json={'body': 'One more thing'}, headers=headers['employee']).status_code == 409
