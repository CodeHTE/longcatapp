import os
import sys
import requests
from flask import Flask, request, jsonify, g
from flask_cors import CORS
import sqlite3
import psycopg2
import psycopg2.extras

app = Flask(__name__)
CORS(app)  # 允许跨域

# ---------- 配置 ----------
LONG_CAT_API_KEY = os.environ.get('LONG_CAT_API_KEY')
if not LONG_CAT_API_KEY:
    raise ValueError("环境变量 LONG_CAT_API_KEY 未设置")

LONG_CAT_BASE_URL = "https://api.longcat.chat/openai/v1/chat/completions"

# 数据库连接：优先使用 PostgreSQL（通过 DATABASE_URL），否则使用 SQLite
DATABASE_URL = os.environ.get('DATABASE_URL')   # Render 会自动提供
USE_POSTGRES = DATABASE_URL is not None

if USE_POSTGRES:
    # Render 提供的 DATABASE_URL 可能以 "postgres://" 开头，需要改为 "postgresql://"
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# ---------- 数据库连接与初始化 ----------
def get_db():
    """获取数据库连接（每个请求一个连接）"""
    if 'db' not in g:
        if USE_POSTGRES:
            g.db = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            g.db = sqlite3.connect('longcat_chat.db')
            g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(error):
    """关闭数据库连接"""
    db = g.pop('db', None)
    if db is not None:
        db.close()

def init_db():
    """初始化数据库表（如果不存在）"""
    if USE_POSTGRES:
        conn = psycopg2.connect(DATABASE_URL)
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS conversations (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                reasoning TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()
        cur.close()
        conn.close()
    else:
        conn = sqlite3.connect('longcat_chat.db')
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                reasoning TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id)
            )
        ''')
        conn.commit()
        conn.close()

# 启动时初始化数据库
init_db()

# ---------- API 路由 ----------
@app.route('/api/history', methods=['GET'])
def get_history():
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute('SELECT id, title, created_at FROM conversations ORDER BY created_at DESC')
        convos = cur.fetchall()
    else:
        convos = db.execute('SELECT id, title, created_at FROM conversations ORDER BY created_at DESC').fetchall()
    return jsonify([dict(convo) for convo in convos])

@app.route('/api/history/<int:conv_id>', methods=['GET'])
def get_conversation(conv_id):
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute('SELECT role, content, reasoning FROM messages WHERE conversation_id = %s ORDER BY timestamp', (conv_id,))
        messages = cur.fetchall()
    else:
        messages = db.execute('SELECT role, content, reasoning FROM messages WHERE conversation_id = ? ORDER BY timestamp', (conv_id,)).fetchall()
    return jsonify([dict(msg) for msg in messages])

@app.route('/api/new', methods=['POST'])
def new_conversation():
    data = request.json
    title = data.get('title', '新对话')
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute('INSERT INTO conversations (title) VALUES (%s) RETURNING id', (title,))
        conv_id = cur.fetchone()['id']
        db.commit()
    else:
        cur = db.execute('INSERT INTO conversations (title) VALUES (?)', (title,))
        db.commit()
        conv_id = cur.lastrowid
    return jsonify({'conversation_id': conv_id})

@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.json
    conversation_id = data.get('conversation_id')
    model = data.get('model')
    user_message = data.get('message')
    enable_thinking = data.get('enable_thinking', False)
    thinking_budget = data.get('thinking_budget', 1024)

    if not all([conversation_id, model, user_message]):
        return jsonify({'error': '缺少必要参数'}), 400

    db = get_db()

    # 1. 保存用户消息
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute(
            'INSERT INTO messages (conversation_id, role, content) VALUES (%s, %s, %s)',
            (conversation_id, 'user', user_message)
        )
        db.commit()
    else:
        db.execute(
            'INSERT INTO messages (conversation_id, role, content) VALUES (?, ?, ?)',
            (conversation_id, 'user', user_message)
        )
        db.commit()

    # 2. 获取历史消息作为上下文
    if USE_POSTGRES:
        cur.execute(
            'SELECT role, content FROM messages WHERE conversation_id = %s ORDER BY timestamp',
            (conversation_id,)
        )
        history_rows = cur.fetchall()
    else:
        history_rows = db.execute(
            'SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY timestamp',
            (conversation_id,)
        ).fetchall()
    history = [{'role': row['role'], 'content': row['content']} for row in history_rows]

    # 3. 调用 Long Cat API
    headers = {
        'Authorization': f'Bearer {LONG_CAT_API_KEY}',
        'Content-Type': 'application/json'
    }
    payload = {
        'model': model,
        'messages': history,
        'stream': False,
        'max_tokens': 1500,
        'temperature': 0.7,
    }
    if enable_thinking and 'Thinking' in model:
        payload['enable_thinking'] = True
        payload['thinking_budget'] = thinking_budget

    try:
        response = requests.post(LONG_CAT_BASE_URL, json=payload, headers=headers, timeout=60)
        response.raise_for_status()
        result = response.json()
    except requests.exceptions.RequestException as e:
        return jsonify({'error': f'调用 Long Cat API 失败: {str(e)}'}), 502
    except Exception as e:
        return jsonify({'error': f'未知错误: {str(e)}'}), 500

    # 4. 解析响应
    try:
        choice = result['choices'][0]
        assistant_message = choice['message']['content']
        reasoning = choice['message'].get('reasoning') or choice['message'].get('thinking')
    except (KeyError, IndexError) as e:
        return jsonify({'error': 'API 响应格式异常'}), 502

    # 5. 保存助手消息
    if USE_POSTGRES:
        cur.execute(
            'INSERT INTO messages (conversation_id, role, content, reasoning) VALUES (%s, %s, %s, %s)',
            (conversation_id, 'assistant', assistant_message, reasoning)
        )
        db.commit()
    else:
        db.execute(
            'INSERT INTO messages (conversation_id, role, content, reasoning) VALUES (?, ?, ?, ?)',
            (conversation_id, 'assistant', assistant_message, reasoning)
        )
        db.commit()

    # 6. 如果对话标题还是默认的，用第一条用户消息更新
    if USE_POSTGRES:
        cur.execute('SELECT title FROM conversations WHERE id = %s', (conversation_id,))
        title_row = cur.fetchone()
        if title_row and title_row['title'] == '新对话':
            new_title = user_message[:20] + ('...' if len(user_message) > 20 else '')
            cur.execute('UPDATE conversations SET title = %s WHERE id = %s', (new_title, conversation_id))
            db.commit()
    else:
        title_row = db.execute('SELECT title FROM conversations WHERE id = ?', (conversation_id,)).fetchone()
        if title_row and title_row['title'] == '新对话':
            new_title = user_message[:20] + ('...' if len(user_message) > 20 else '')
            db.execute('UPDATE conversations SET title = ? WHERE id = ?', (new_title, conversation_id))
            db.commit()

    return jsonify({
        'conversation_id': conversation_id,
        'message': assistant_message,
        'reasoning': reasoning,
        'model': model
    })

# ---------- 健康检查（Render 会定期访问，确保服务不进入空闲）----------
@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'}), 200

# ---------- 启动 ----------
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    app.run(host='0.0.0.0', port=port, debug=False)