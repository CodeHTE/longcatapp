from flask import Flask, request, jsonify, g
from flask_cors import CORS
import sqlite3
import requests
import os
from datetime import datetime

app = Flask(__name__)
CORS(app)  # 允许前端跨域

# 从环境变量读取配置
LONG_CAT_API_KEY = os.environ.get('LONG_CAT_API_KEY')
# Long Cat API 的 OpenAI 兼容端点
LONG_CAT_BASE_URL = "https://api.longcat.chat/openai/v1/chat/completions"

DATABASE = '/home/你的用户名/longcat_chat.db'  # 替换为你的 PythonAnywhere 路径

def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

def init_db():
    with app.app_context():
        db = get_db()
        cursor = db.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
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
        db.commit()

init_db()

# ---------- API 路由 ----------

@app.route('/api/history', methods=['GET'])
def get_history():
    db = get_db()
    convos = db.execute('SELECT id, title, created_at FROM conversations ORDER BY created_at DESC').fetchall()
    return jsonify([dict(convo) for convo in convos])

@app.route('/api/history/<int:conv_id>', methods=['GET'])
def get_conversation(conv_id):
    db = get_db()
    messages = db.execute('SELECT role, content, reasoning FROM messages WHERE conversation_id = ? ORDER BY timestamp', (conv_id,)).fetchall()
    return jsonify([dict(msg) for msg in messages])

@app.route('/api/new', methods=['POST'])
def new_conversation():
    data = request.json
    title = data.get('title', '新对话')
    db = get_db()
    cursor = db.cursor()
    cursor.execute('INSERT INTO conversations (title) VALUES (?)', (title,))
    db.commit()
    return jsonify({'conversation_id': cursor.lastrowid})

@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.json
    conversation_id = data.get('conversation_id')
    model = data.get('model')
    user_message = data.get('message')
    enable_thinking = data.get('enable_thinking', False)   # 前端传递的思考开关
    thinking_budget = data.get('thinking_budget', 1024)    # 默认思考预算

    if not conversation_id or not user_message or not model:
        return jsonify({'error': 'Missing parameters'}), 400

    db = get_db()

    # 1. 保存用户消息
    db.execute(
        'INSERT INTO messages (conversation_id, role, content) VALUES (?, ?, ?)',
        (conversation_id, 'user', user_message)
    )
    db.commit()

    # 2. 获取该对话历史（用于上下文）
    history = db.execute(
        'SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY timestamp',
        (conversation_id,)
    ).fetchall()

    # 3. 构造 Long Cat API 请求（OpenAI 风格）
    headers = {
        'Authorization': f'Bearer {LONG_CAT_API_KEY}',
        'Content-Type': 'application/json'
    }
    payload = {
        'model': model,
        'messages': [{'role': msg['role'], 'content': msg['content']} for msg in history],
        'stream': False,
        'max_tokens': 1500,  # 可根据需要调整或从前端接收
        'temperature': 0.7,
    }

    # 如果模型是思考模型且启用思考，添加相关参数
    if enable_thinking and 'Thinking' in model:  # 简单判断，也可根据实际模型列表精确控制
        payload['enable_thinking'] = True
        payload['thinking_budget'] = thinking_budget

    try:
        response = requests.post(LONG_CAT_BASE_URL, json=payload, headers=headers, timeout=60)
        response.raise_for_status()
        result = response.json()
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    # 4. 解析回复（兼容可能的思考字段）
    try:
        choice = result['choices'][0]
        assistant_message = choice['message']['content']
        # 尝试获取思考过程（可能字段名：reasoning, thinking 等）
        reasoning = choice['message'].get('reasoning') or choice['message'].get('thinking') or None
    except (KeyError, IndexError) as e:
        return jsonify({'error': 'Unexpected API response format'}), 502

    # 5. 保存助手消息
    db.execute(
        'INSERT INTO messages (conversation_id, role, content, reasoning) VALUES (?, ?, ?, ?)',
        (conversation_id, 'assistant', assistant_message, reasoning)
    )
    db.commit()

    # 6. 如果对话标题是默认的，用第一条用户消息更新
    title_check = db.execute('SELECT title FROM conversations WHERE id = ?', (conversation_id,)).fetchone()
    if title_check and title_check['title'] == '新对话':
        new_title = user_message[:20] + ('...' if len(user_message) > 20 else '')
        db.execute('UPDATE conversations SET title = ? WHERE id = ?', (new_title, conversation_id))
        db.commit()

    return jsonify({
        'conversation_id': conversation_id,
        'message': assistant_message,
        'reasoning': reasoning,
        'model': model
    })

if __name__ == '__main__':
    app.run(debug=True)