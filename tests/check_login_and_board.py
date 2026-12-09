import requests
import os

base = 'http://127.0.0.1:3000'
s = requests.Session()
resp = s.post(base + '/api/login', json={'student_id':'1214','password':os.environ['ADMIN_PASSWORD']})
print('login status', resp.status_code)
print(resp.text)
resp2 = s.get(base + '/board/resource')
print('board status', resp2.status_code)
print('has button', '글 작성 / 파일 업로드' in resp2.text)
print('has logout', '/logout' in resp2.text)
