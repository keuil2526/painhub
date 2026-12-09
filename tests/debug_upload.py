from app import app

client = app.test_client()
with client.session_transaction() as sess:
    sess['student_id'] = '1214'
    sess['name'] = '관리자'
    sess['is_admin'] = 1

with open('static/css/style.css', 'rb') as f:
    resp = client.post('/api/posts/upload', data={
        'category': 'resource',
        'title': '테스트',
        'content': '본문',
        'is_anonymous': 'false',
        'file': (f, 'style.css')
    }, content_type='multipart/form-data')

print('status', resp.status_code)
print(resp.get_data(as_text=True))
print(resp.get_json())
