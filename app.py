import os
import re
import time
import secrets
import sqlite3
import tempfile
import zipfile
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_from_directory, abort, send_file
from flask_mail import Mail, Message
from werkzeug.security import generate_password_hash, check_password_hash
import mimetypes
from urllib.parse import quote, unquote
from werkzeug.middleware.proxy_fix import ProxyFix

# 비밀값은 코드가 아니라 같은 폴더의 .env 파일(또는 환경변수)에서 읽음
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
if os.path.exists(ENV_PATH):
    with open(ENV_PATH, encoding='utf-8') as f:
        for line in f:
            key, sep, value = line.strip().partition('=')
            if sep and not key.startswith('#'):
                os.environ.setdefault(key.strip(), value.strip())

# 세션 암호화 키가 없으면 무작위로 만들어 .env에 저장 (재시작해도 로그인 유지)
if not os.environ.get("SECRET_KEY"):
    os.environ["SECRET_KEY"] = secrets.token_hex(32)
    with open(ENV_PATH, 'a', encoding='utf-8') as f:
        f.write(f"\nSECRET_KEY={os.environ['SECRET_KEY']}\n")
    os.chmod(ENV_PATH, 0o600)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # Caddy 뒤에서 실제 접속자 IP 사용

# 세션 암호화 키
app.secret_key = os.environ["SECRET_KEY"]
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # 다른 사이트에서 몰래 보내는 요청(CSRF) 차단

# ==========================================
# 0. 업로드 설정
# ==========================================
UPLOAD_FOLDER = os.path.join('static', 'uploads')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 업로드 폴더가 없으면 생성
DATABASE = 'database.db'
# 비공개 글 정보는 원래 DB 구조를 건드리지 않도록 별도 파일에 저장
SECRET_DB = 'secret.db'
# 비공개 글 첨부파일은 static 밖에 저장해 주소를 알아도 바로 받을 수 없게 함
SECRET_FOLDER = 'secret_uploads'
os.makedirs(SECRET_FOLDER, exist_ok=True)



# ==========================================
# 1. Flask-Mail (이메일 발송) 설정
# ==========================================
app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True
app.config['MAIL_USERNAME'] = os.environ.get("MAIL_USERNAME")
app.config['MAIL_PASSWORD'] = os.environ.get("MAIL_PASSWORD")
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get("MAIL_USERNAME")
if not app.config['MAIL_PASSWORD']:
    print("⚠️ .env에 MAIL_USERNAME / MAIL_PASSWORD가 없어 메일 발송이 실패합니다.")

mail = Mail(app)

# ==========================================
# 2. 데이터베이스 연동 Helper Function
# ==========================================

def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row  # Dict 형태처럼 칼럼명으로 데이터 접근 가능
    return conn

# DB 초기화 및 관리자 계정 생성 함수
def init_db():
    conn = get_db()
    cursor = conn.cursor()
    
    # 1. 테이블 생성
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            student_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            is_admin INTEGER DEFAULT 0
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT,
            file_path TEXT,
            author_id TEXT,
            is_anonymous INTEGER DEFAULT 0,
            views INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)
        ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            author_id TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(post_id) REFERENCES posts(id) on DELETE CASCADE
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            student_id TEXT NOT NULL,
            UNIQUE(post_id, student_id)
            )
    ''')
    
    # 2. 서버 시작 시 관리자 계정 자동 생성 (없을 경우에만, 비밀번호는 .env의 ADMIN_PASSWORD)
    admin_student_id = "1214"
    admin_email = "binjongyi@gmail.com"
    admin_password = os.environ.get("ADMIN_PASSWORD")

    cursor.execute("SELECT student_id FROM users WHERE student_id = ? OR email = ?", (admin_student_id, admin_email))
    existing_user = cursor.fetchone()

    if not existing_user and admin_password:
        hashed_password = generate_password_hash(admin_password)
        cursor.execute("""
            INSERT INTO users (student_id, name, email, password, is_admin)
            VALUES (?, ?, ?, ?, ?)
        """, (admin_student_id, "관리자", admin_email, hashed_password, 1))

    conn.commit()
    conn.close()

# ==========================================
# 보안 Helper
# ==========================================
# shortcut: 실패 횟수·인증번호를 메모리에 보관해 서버 재시작 시 초기화되고 프로세스 여러 개면 공유 안 됨. 그렇게 운영하면 DB로 옮길 것.
_attempts = {}
_codes = {}
STUDENT_ID_RE = re.compile(r'^[0-9A-Za-z가-힣 _-]{1,30}$')


def client_ip():
    return request.remote_addr or ''


def too_many(key, limit, window=900):
    now = time.time()
    recent = [t for t in _attempts.get(key, []) if now - t < window]
    _attempts[key] = recent
    return len(recent) >= limit


def record_attempt(key):
    _attempts.setdefault(key, []).append(time.time())


def issue_code(key):
    code = str(secrets.randbelow(900000) + 100000)
    _codes[key] = {"code": code, "expires": time.time() + 180, "tries": 0}  # 3분 유효
    return code


def check_code(key, user_code):
    entry = _codes.get(key)
    if not entry or time.time() > entry["expires"]:
        _codes.pop(key, None)
        return False
    if secrets.compare_digest(entry["code"], str(user_code or '')):
        _codes.pop(key, None)
        return True
    entry["tries"] += 1
    if entry["tries"] >= 5:  # 5번 틀리면 인증번호 폐기
        _codes.pop(key, None)
    return False


def current_is_admin():
    # 세션 값 대신 DB 기준으로 확인 (관리자 해제 즉시 반영)
    student_id = session.get("student_id")
    if not student_id:
        return False
    conn = get_db()
    row = conn.execute("SELECT is_admin FROM users WHERE student_id = ?", (student_id,)).fetchone()
    conn.close()
    return bool(row and row["is_admin"])


def safe_original_name(filename):
    # 한글·공백은 살리고 경로 문자, 제어 문자, 앞쪽 점만 제거
    name = filename.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(ch for ch in name if ch.isprintable()).strip().lstrip('.')
    stem, dot, ext = name.rpartition('.')
    if not dot:
        stem, ext = name, ''
    ext = f".{ext}" if dot else ''
    while len((stem + ext).encode('utf-8')) > 200:  # 리눅스 파일명 255바이트 제한
        stem = stem[:-1]
    return (stem + ext) if stem.strip() else f"file{ext}"


def secret_db():
    # 원래 DB 구조를 바꾸지 않으려고 추가 정보(비공개 비밀번호, 2번째 이후 첨부파일)는 이 파일에 저장
    conn = sqlite3.connect(SECRET_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS secret_posts (post_id INTEGER PRIMARY KEY, secret_hash TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS post_files (id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL, file_path TEXT NOT NULL)")
    return conn


def file_paths_of(post):
    # 첫 파일은 posts.file_path, 나머지는 post_files (업로드 순서대로)
    paths = [post["file_path"]] if post["file_path"] else []
    conn = secret_db()
    paths += [r[0] for r in conn.execute("SELECT file_path FROM post_files WHERE post_id = ? ORDER BY id", (post["id"],))]
    conn.close()
    return paths


def secret_hash_of(post_id):
    conn = secret_db()
    row = conn.execute("SELECT secret_hash FROM secret_posts WHERE post_id = ?", (post_id,)).fetchone()
    conn.close()
    return row[0] if row else None


def get_post(post_id):
    conn = get_db()
    post = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    conn.close()
    return post


def can_view(post):
    # 비공개 글: 작성자 / 관리자 / 비밀번호로 연 사람만
    if not secret_hash_of(post["id"]):
        return True
    if session.get("student_id") == post["author_id"] or current_is_admin():
        return True
    return post["id"] in session.get("unlocked_posts", [])


def present(post):
    # 화면·API로 내보낼 글 정보 (잠긴 비공개 글은 내용 숨김)
    post = dict(post)
    post["is_secret"] = 1 if secret_hash_of(post["id"]) else 0
    if post["is_secret"] and not can_view(post):
        post.update(title="🔒 비공개 글", content="", file_path=None, files=[], author_id=None, is_anonymous=1, locked=1)
        return post
    paths = file_paths_of(post)
    if post["is_secret"]:
        paths = [f"/api/posts/{post['id']}/file/{i}/{path.rsplit('/', 1)[-1]}" for i, path in enumerate(paths)]
    post["files"] = paths
    post["file_path"] = paths[0] if paths else None
    return post


# app 실행 시 데이터베이스 테이블 및 관리자 생성
with app.app_context():
    init_db()


# ==========================================
# 3. 페이지 렌더링 라우트 (HTML 연결)
# ==========================================

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/login")
def login_page():
    if session.get("student_id"):
        return redirect(url_for("index"))
    return render_template("login.html")

@app.route("/register")
def register_page():
    if session.get("student_id"):
        return redirect(url_for("index"))
    return render_template("register.html")

@app.route("/find-account")
def find_account_page():
    return render_template("find_account.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/board/video")
def video_board():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM posts WHERE category = 'video' ORDER BY created_at DESC")
    posts = [present(p) for p in cursor.fetchall()]
    conn.close()
    return render_template("board.html", category_name="영상 게시판", category="video", posts=posts)

@app.route("/board/resource")
def resource_board():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM posts WHERE category = 'resource' ORDER BY created_at DESC")
    posts = [present(p) for p in cursor.fetchall()]
    conn.close()
    return render_template("board.html", category_name="자료 게시판", category="resource", posts=posts)

@app.route("/admin")
def admin_page():
    if not current_is_admin():
        return "<script>alert('관리자 권한이 필요합니다.'); location.href='/';</script>"
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT student_id, name, email, is_admin FROM users")
    users = cursor.fetchall()
    cursor.execute("SELECT * FROM posts ORDER BY created_at DESC")
    posts = cursor.fetchall()
    conn.close()
    return render_template("admin.html", users=users, posts=posts)


# ==========================================
# 4. API 라우트 (비동기 AJAX 통신)
# ==========================================

# ------------------------------------------
# [로그인 API] (비밀번호 해시 검증 적용)
# ------------------------------------------
@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json()
    student_id = data.get("student_id")
    password = data.get("password")

    if not student_id or not password:
        return jsonify({"success": False, "message": "학번과 비밀번호를 모두 입력해 주세요."}), 400

    limit_key = f"login:{client_ip()}:{student_id}"
    if too_many(limit_key, 10):
        return jsonify({"success": False, "message": "로그인 시도가 너무 많습니다. 15분 후 다시 시도해 주세요."}), 429

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT student_id, name, is_admin, password FROM users WHERE student_id = ?", (student_id,))
    user = cursor.fetchone()
    conn.close()

    # check_password_hash를 사용하여 해싱된 비밀번호 검증
    if user and check_password_hash(user["password"], password):
        session["student_id"] = user["student_id"]
        session["name"] = user["name"]
        session["is_admin"] = user["is_admin"]
        return jsonify({"success": True, "message": "로그인 성공!"})
    else:
        record_attempt(limit_key)
        return jsonify({"success": False, "message": "학번 또는 비밀번호가 올바르지 않습니다."}), 401


# ------------------------------------------
# [회원가입 - 이메일 인증 API]
# ------------------------------------------
@app.route("/api/send-auth-code", methods=["POST"])
def send_auth_code():
    data = request.get_json()
    email = data.get("email")

    if not email:
        return jsonify({"success": False, "message": "이메일을 입력해 주세요."}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT student_id FROM users WHERE email = ?", (email,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": "이미 등록된 이메일 주소입니다."}), 400
    conn.close()

    mail_key = f"mail:{client_ip()}"
    if too_many(mail_key, 5):
        return jsonify({"success": False, "message": "인증번호 요청이 너무 많습니다. 15분 후 다시 시도해 주세요."}), 429
    record_attempt(mail_key)

    auth_code = issue_code(f"reg:{email}")
    session["auth_email"] = email
    session.pop("email_verified", None)

    try:
        msg = Message("[Painhub] 회원가입 이메일 인증번호", recipients=[email])
        msg.body = f"안녕하세요, Painhub 회원가입 인증번호는 [{auth_code}] 입니다.\n3분 이내에 입력해 주세요."
        mail.send(msg)
        return jsonify({"success": True, "message": "인증번호가 전송되었습니다."})
    except Exception as e:
        print("메일 발송 에러:", e)
        return jsonify({"success": False, "message": "이메일 발송에 실패했습니다."}), 500


@app.route("/api/verify-auth-code", methods=["POST"])
def verify_auth_code():
    data = request.get_json()
    user_code = data.get("code")
    email = session.get("auth_email")

    if email and check_code(f"reg:{email}", user_code):
        session["email_verified"] = True
        return jsonify({"success": True})
    else:
        return jsonify({"success": False, "message": "인증번호가 일치하지 않습니다."}), 400


# ------------------------------------------
# [회원가입 완료 API] (비밀번호 해시 저장 적용)
# ------------------------------------------
@app.route("/api/register", methods=["POST"])
def api_register():
    if not session.get("email_verified"):
        return jsonify({"success": False, "message": "이메일 인증이 완료되지 않았습니다."}), 400

    data = request.get_json()
    student_id = str(data.get("student_id") or "").strip()
    name = str(data.get("name") or "").strip()
    email = session.get("auth_email")  # 인증받은 이메일만 사용 (요청 값으로 바꿔치기 방지)
    password = data.get("password")

    if not all([student_id, name, email, password]):
        return jsonify({"success": False, "message": "모든 항목을 입력해 주세요."}), 400
    if not STUDENT_ID_RE.match(student_id) or len(name) > 30:
        return jsonify({"success": False, "message": "학번은 30자 이내의 한글, 영문, 숫자만 사용할 수 있습니다."}), 400
    if len(password) < 8:
        return jsonify({"success": False, "message": "비밀번호는 8자 이상이어야 합니다."}), 400

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT student_id FROM users WHERE student_id = ?", (student_id,))
    if cursor.fetchone():
        conn.close()
        return jsonify({"success": False, "message": "이미 존재하는 학번입니다."}), 400

    hashed_password = generate_password_hash(password)

    cursor.execute("""
        INSERT INTO users (student_id, name, email, password, is_admin)
        VALUES (?, ?, ?, ?, 0)
    """, (student_id, name, email, hashed_password))

    conn.commit()
    conn.close()

    session.pop("auth_email", None)
    session.pop("email_verified", None)

    return jsonify({"success": True})


# ------------------------------------------
# [아이디 찾기 API]
# ------------------------------------------
@app.route("/api/find-id", methods=["POST"])
def api_find_id():
    data = request.get_json()
    name = data.get("name")
    email = data.get("email")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT student_id FROM users WHERE name = ? AND email = ?", (name, email))
    user = cursor.fetchone()
    conn.close()

    if user:
        return jsonify({"success": True, "student_id": user["student_id"]})
    else:
        return jsonify({"success": False, "message": "일치하는 회원 정보가 없습니다."}), 404


# ------------------------------------------
# [비밀번호 재설정 API]
# ------------------------------------------
@app.route("/api/send-pw-code", methods=["POST"])
def send_pw_code():
    data = request.get_json()
    student_id = data.get("student_id")
    email = data.get("email")

    mail_key = f"mail:{client_ip()}"
    if too_many(mail_key, 5):
        return jsonify({"success": False, "message": "인증번호 요청이 너무 많습니다. 15분 후 다시 시도해 주세요."}), 429
    record_attempt(mail_key)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT student_id FROM users WHERE student_id = ? AND email = ?", (student_id, email))
    user = cursor.fetchone()
    conn.close()

    if not user:
        return jsonify({"success": False, "message": "학번 또는 이메일 정보가 일치하지 않습니다."}), 404

    auth_code = issue_code(f"pw:{student_id}")
    session["pw_reset_student_id"] = student_id
    session.pop("pw_reset_verified", None)

    try:
        msg = Message("[Painhub] 비밀번호 재설정 인증번호", recipients=[email])
        msg.body = f"안녕하세요, 비밀번호 재설정을 위한 인증번호는 [{auth_code}] 입니다."
        mail.send(msg)
        return jsonify({"success": True})
    except Exception as e:
        print("메일 발송 에러:", e)
        return jsonify({"success": False, "message": "메일 발송 실패"}), 500


@app.route("/api/verify-pw-code", methods=["POST"])
def verify_pw_code():
    data = request.get_json()
    code = data.get("code")

    student_id = session.get("pw_reset_student_id")
    if student_id and check_code(f"pw:{student_id}", code):
        session["pw_reset_verified"] = True
        return jsonify({"success": True})
    else:
        return jsonify({"success": False, "message": "인증번호가 일치하지 않습니다."}), 400


@app.route("/api/reset-password", methods=["POST"])
def reset_password():
    if not session.get("pw_reset_verified"):
        return jsonify({"success": False, "message": "인증이 완료되지 않았습니다."}), 400

    data = request.get_json()
    new_password = data.get("new_password")
    student_id = session.get("pw_reset_student_id")

    if not new_password:
        return jsonify({"success": False, "message": "새 비밀번호를 입력해 주세요."}), 400
    if len(new_password) < 8:
        return jsonify({"success": False, "message": "비밀번호는 8자 이상이어야 합니다."}), 400

    hashed_password = generate_password_hash(new_password)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET password = ? WHERE student_id = ?", (hashed_password, student_id))
    conn.commit()
    conn.close()

    session.pop("pw_reset_student_id", None)
    session.pop("pw_reset_verified", None)

    return jsonify({"success": True})


# ==========================================
# 업로드 API
# ==========================================
@app.route("/api/posts/upload", methods=["POST"])
def upload_post():
    if not session.get("student_id"):
        return jsonify({"success": False, "message": "로그인이 필요합니다."}), 401

    category = request.form.get("category")
    title = request.form.get("title")
    content = request.form.get("content", "")
    files = [f for f in request.files.getlist("file") if f and f.filename]
    is_anonymous = 1 if request.form.get("is_anonymous") == "true" else 0
    is_secret = request.form.get("is_secret") == "true"
    secret_password = request.form.get("secret_password", "")
    if is_secret and len(secret_password) < 4:
        return jsonify({"success": False, "message": "비공개 글 비밀번호는 4자 이상이어야 합니다."}), 400

    if not category or not title:
        return jsonify({"success": False, "message": "카테고리, 제목은 필수 입력 항목입니다."}), 400

    # 파일 형식은 제한하지 않음 (업로드 파일은 다운로드로만 내려가 브라우저에서 실행되지 않음)
    if category not in ("video", "resource"):
        return jsonify({"success": False, "message": "잘못된 게시판입니다."}), 400

    saved_paths = []
    for file in files:
        # 원본 이름을 지키려고 무작위 폴더 안에 원본 이름 그대로 저장 (DB 구조 변경 없이 file_path만으로 이름 복원)
        filename = safe_original_name(file.filename)
        folder = secrets.token_hex(8)
        base = SECRET_FOLDER if is_secret else app.config['UPLOAD_FOLDER']
        os.makedirs(os.path.join(base, folder))
        file.save(os.path.join(base, folder, filename))
        saved_paths.append(f"{SECRET_FOLDER}/{folder}/{quote(filename)}" if is_secret else f"/static/uploads/{folder}/{quote(filename)}")
    file_path = saved_paths[0] if saved_paths else None

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO posts (category, title, content, file_path, author_id, is_anonymous)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (category, title, content, file_path, session["student_id"], is_anonymous))
    conn.commit()
    post_id = cursor.lastrowid
    conn.close()
    if is_secret or len(saved_paths) > 1:
        sconn = secret_db()
        if is_secret:
            sconn.execute("INSERT INTO secret_posts (post_id, secret_hash) VALUES (?, ?)", (post_id, generate_password_hash(secret_password)))
        sconn.executemany("INSERT INTO post_files (post_id, file_path) VALUES (?, ?)", [(post_id, p) for p in saved_paths[1:]])
        sconn.commit()
        sconn.close()

    return jsonify({"success": True})

@app.route("/api/posts/delete/<int:post_id>", methods=["POST"])
def delete_post(post_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT author_id FROM posts WHERE id = ?", (post_id,))
    post = cursor.fetchone()

    if not post:
        conn.close()
        return jsonify({"success": False, "message": "존재하지 않는 게시글입니다."}), 404

    if current_is_admin() or session.get("student_id") == post["author_id"]:
        cursor.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        conn.commit()
        conn.close()
        sconn = secret_db()
        sconn.execute("DELETE FROM secret_posts WHERE post_id = ?", (post_id,))
        sconn.execute("DELETE FROM post_files WHERE post_id = ?", (post_id,))
        sconn.commit()
        sconn.close()
        return jsonify({"success": True})
    
    conn.close()
    return jsonify({"success": False, "message": "권한이 없습니다."}), 403

@app.route("/api/admin/toggle-role", methods=["POST"])
def toggle_user_role():
    if not current_is_admin():
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403
    data = request.get_json()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET is_admin = ? WHERE student_id = ?", (1 if data.get("is_admin") else 0, data.get("student_id")))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route('/api/posts/<int:post_id>', methods=['GET'])
def get_post_detail(post_id):
    post = get_post(post_id)
    if post and not can_view(post):
        return jsonify({"success": False, "locked": True, "message": "비공개 글입니다. 비밀번호를 입력해 주세요."}), 403

    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("UPDATE posts SET views = views + 1 WHERE id = ?", (post_id,))
    conn.commit()
    
    cursor.execute("SELECT * FROM posts WHERE id = ?", (post_id,))
    post = cursor.fetchone()
    
    if not post:
        conn.close()
        return jsonify({"success": False, "message": "게시글을 찾을 수 없습니다."}), 404
        
    cursor.execute("SELECT * FROM comments WHERE post_id = ? ORDER BY created_at ASC", (post_id,))
    comments = cursor.fetchall()
    
    cursor.execute("SELECT COUNT(*) FROM likes WHERE post_id = ?", (post_id,))
    like_count = cursor.fetchone()[0]
    
    user_liked = False
    if session.get('student_id'):
        cursor.execute("SELECT 1 FROM likes WHERE post_id = ? AND student_id = ?", (post_id, session.get('student_id')))
        user_liked = cursor.fetchone() is not None
        
    conn.close()
    
    post = present(post)
    # 익명 글은 작성자 본인과 관리자에게만 작성자 학번 공개
    if post["is_anonymous"] and not (current_is_admin() or session.get("student_id") == post["author_id"]):
        post["author_id"] = None

    return jsonify({
        "success": True,
        "post": post,
        "comments": [dict(c) for c in comments],
        "like_count": like_count,
        "user_liked": user_liked
    })

@app.route('/api/posts/<int:post_id>/comments', methods=['POST'])
def add_comment(post_id):
    if 'student_id' not in session:
        return jsonify({'success': False, 'message': '로그인이 필요합니다.'}), 401

    post = get_post(post_id)
    if not post or not can_view(post):
        return jsonify({'success': False, 'message': '권한이 없습니다.'}), 403

    data = request.get_json()
    content = data.get('content')
    author_id = session.get('student_id')

    if not content:
        return jsonify({'success': False, 'message': '내용을 입력해주세요.'}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO comments (post_id, author_id, content) VALUES (?, ?, ?)",
        (post_id, author_id, content)
    )
    conn.commit()
    
    # [수정] 방금 등록된 댓글의 ID와 작성일자 정보를 함께 반환하여 프론트엔드가 즉시 렌더링할 수 있도록 지원
    new_comment_id = cursor.lastrowid
    cursor.execute("SELECT * FROM comments WHERE id = ?", (new_comment_id,))
    new_comment = cursor.fetchone()
    conn.close()

    return jsonify({
        'success': True, 
        'message': '댓글이 등록되었습니다.',
        'comment': dict(new_comment)
    })

@app.route('/api/posts/<int:post_id>/like', methods=['POST'])
def toggle_like(post_id):
    if 'student_id' not in session:
        return jsonify({'success': False, 'message': '로그인이 필요합니다.'}), 401
        
    post = get_post(post_id)
    if not post or not can_view(post):
        return jsonify({'success': False, 'message': '권한이 없습니다.'}), 403

    student_id = session['student_id']
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("SELECT id FROM likes WHERE post_id = ? AND student_id = ?", (post_id, student_id))
    like_entry = cursor.fetchone()
    
    if like_entry:
        cursor.execute("DELETE FROM likes WHERE post_id = ? AND student_id = ?", (post_id, student_id))
        is_liked = False
    else:
        cursor.execute("INSERT INTO likes (post_id, student_id) VALUES (?, ?)", (post_id, student_id))
        is_liked = True
        
    conn.commit()
    
    cursor.execute("SELECT COUNT(*) FROM likes WHERE post_id = ?", (post_id,))
    like_count = cursor.fetchone()[0]
    conn.close()
    
    return jsonify({'success': True, 'is_liked': is_liked, 'likes': like_count})
@app.route('/api/posts/<int:post_id>/comments', methods=['GET'])
def get_comments(post_id):
    post = get_post(post_id)
    if post and not can_view(post):
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM comments WHERE post_id = ? ORDER BY created_at ASC", (post_id,))
    comments = cursor.fetchall()
    conn.close()
    
    return jsonify({
        "success": True,
        "comments": [dict(c) for c in comments]
    })
@app.route('/api/posts/<int:post_id>/unlock', methods=['POST'])
def unlock_post(post_id):
    limit_key = f"unlock:{client_ip()}:{post_id}"
    if too_many(limit_key, 10):
        return jsonify({"success": False, "message": "시도가 너무 많습니다. 15분 후 다시 시도해 주세요."}), 429

    post = get_post(post_id)
    if not post:
        return jsonify({"success": False, "message": "존재하지 않는 게시글입니다."}), 404

    password = (request.get_json(silent=True) or {}).get("password") or ""
    secret_hash = secret_hash_of(post_id)
    if can_view(post) or (secret_hash and password and check_password_hash(secret_hash, password)):
        unlocked = session.get("unlocked_posts", [])
        if post_id not in unlocked:
            unlocked.append(post_id)
        session["unlocked_posts"] = unlocked[-50:]  # 쿠키 크기 제한
        return jsonify({"success": True})

    record_attempt(limit_key)
    return jsonify({"success": False, "message": "비밀번호가 일치하지 않습니다."}), 403


@app.route('/api/posts/<int:post_id>/file/<int:index>/<path:name>')
def secret_file(post_id, index, name):
    post = get_post(post_id)
    if not post or not secret_hash_of(post_id) or not can_view(post):
        abort(404)
    paths = file_paths_of(post)
    if index >= len(paths):
        abort(404)
    relative = unquote(paths[index][len(SECRET_FOLDER) + 1:])
    return send_from_directory(SECRET_FOLDER, relative, as_attachment=True)


def disk_path_of(stored_path):
    # DB에 저장된 주소 -> 실제 파일 위치 (업로드 폴더 밖이면 None)
    if stored_path.startswith('/static/'):
        root, relative = 'static', stored_path[len('/static/'):]
    elif stored_path.startswith(SECRET_FOLDER + '/'):
        root, relative = SECRET_FOLDER, stored_path[len(SECRET_FOLDER) + 1:]
    else:
        return None
    root = os.path.abspath(root)
    full = os.path.abspath(os.path.join(root, unquote(relative)))
    return full if full.startswith(root + os.sep) and os.path.isfile(full) else None


@app.route('/api/posts/<int:post_id>/zip')
def download_zip(post_id):
    post = get_post(post_id)
    if not post or not can_view(post):
        abort(404)
    paths = [p for p in (disk_path_of(x) for x in file_paths_of(post)) if p]
    if not paths:
        abort(404)

    # 임시 파일에 묶어서 보냄 (큰 영상도 메모리에 올리지 않음, 보낸 뒤 자동 삭제)
    tmp = tempfile.TemporaryFile()
    used = set()
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
        for full in paths:
            name = os.path.basename(full)
            stem, ext = os.path.splitext(name)
            n = 2
            while name in used:  # 같은 이름이 있으면 '이름 (2).확장자'
                name = f"{stem} ({n}){ext}"
                n += 1
            used.add(name)
            zf.write(full, arcname=name)
    tmp.seek(0)
    title = re.sub(r'[\\/:*?"<>|]', '_', post["title"]).strip() or f"post_{post_id}"
    return send_file(tmp, mimetype='application/zip', as_attachment=True, download_name=f"{title}.zip")


@app.route('/api/comments/delete/<int:comment_id>', methods=['POST'])
def delete_comment(comment_id):
    if 'student_id' not in session:
        return jsonify({'success': False, 'message': '로그인이 필요합니다.'}), 401

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT author_id FROM comments WHERE id = ?", (comment_id,))
    comment = cursor.fetchone()

    if not comment:
        conn.close()
        return jsonify({'success': False, 'message': '존재하지 않는 댓글입니다.'}), 404

    # 관리자이거나 댓글 작성자 본인일 경우 삭제 허용
    if current_is_admin() or session.get("student_id") == comment["author_id"]:
        cursor.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True})

    conn.close()
    return jsonify({'success': False, 'message': '권한이 없습니다.'}), 403

@app.after_request
def add_download_header(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.path.startswith('/static/uploads/'):
        filename = os.path.basename(request.path)
        encoded_filename = quote(filename)
        
        # 파일 확장자에 따른 MIME 타입 감지
        mime_type, _ = mimetypes.guess_type(filename)
        if not mime_type:
            mime_type = "application/octet-stream"
            
        # 다운로드 헤더 및 MIME 타입 적용
        response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_filename}"
        response.headers["Content-Type"] = mime_type
        
    return response

# ==========================================
# 서버 실행
# ==========================================
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=False)