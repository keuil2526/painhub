import os
import tempfile
import unittest
from app import app


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.app = app.test_client()
        with self.app.session_transaction() as sess:
            sess['student_id'] = '1214'
            sess['name'] = '관리자'
            sess['is_admin'] = 1

    def test_upload_requires_file_and_text_fields(self):
        response = self.app.post('/api/posts/upload', data={
            'category': 'resource',
            'title': '테스트 제목',
            'content': '본문',
            'is_anonymous': 'false'
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 200)
        self.assertIn('success', response.get_json())


if __name__ == '__main__':
    unittest.main()
