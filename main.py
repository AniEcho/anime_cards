"""
AniDeck — backend
FastAPI + SQLite + Telegram WebApp auth
"""
import os
import json
import time
import hmac
import random
import hashlib
import secrets
import sqlite3
import base64
import io
import logging
from pathlib import Path
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager, contextmanager
from collections import Counter
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from PIL import Image

# ============================================================
# КОНФИГУРАЦИЯ
# ============================================================
BASE = Path(__file__).resolve().parent          # ← ИСПРАВЛЕНО: было file
CONTENT_DIR = BASE / 'content'
DATA_DIR = BASE / 'data'
DATA_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE / '.env')

DEV_MODE = os.getenv('DEV_MODE', 'false').lower() == 'true'
BOT_TOKEN = os.getenv('BOT_TOKEN', '')

FREE_SECONDS = 20
PUZZLE_COOLDOWN = 15
QUOTES_COOLDOWN = 15

MAX_TRADE_CARDS = 30
MAX_CRAFT_CARDS = 10
MAX_PROMO_CODE_LEN = 32
MAX_USERNAME_LEN = 100

CRAFT_RECIPES = {
    'Необычная':   {'from': 'Обычная',     'amount': 3},
    'Редкая':      {'from': 'Необычная',   'amount': 3},
    'Эпическая':   {'from': 'Редкая',      'amount': 3},
    'Легендарная': {'from': 'Эпическая',   'amount': 2},
    'Мифическая':  {'from': 'Легендарная', 'amount': 3},
}

POINTS = {
    'Обычная': 100, 'Необычная': 250, 'Редкая': 500,
    'Эпическая': 750, 'Легендарная': 1000, 'Мифическая': 2500,
}

DROP_WEIGHTS = {
    'Обычная': 500, 'Необычная': 250, 'Редкая': 150,
    'Эпическая': 75, 'Легендарная': 15, 'Мифическая': 10,
}

DB = DATA_DIR / 'game.db'

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('anideck')


# ============================================================
# БАЗА ДАННЫХ
# ============================================================
@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA journal_mode=WAL')
    try:
        con.execute('BEGIN IMMEDIATE')
        yield con
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    finally:
        con.close()


def initialize():
    with db() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                photo_url TEXT DEFAULT '',
                username TEXT DEFAULT '',
                last_free REAL NOT NULL DEFAULT 0,
                promo_activated TEXT DEFAULT '',
                showcase_1 INTEGER DEFAULT NULL,
                showcase_2 INTEGER DEFAULT NULL,
                showcase_3 INTEGER DEFAULT NULL
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY,
                anime TEXT NOT NULL,
                name TEXT NOT NULL,
                rarity TEXT NOT NULL,
                image TEXT NOT NULL
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS inventory (
                user_id INTEGER REFERENCES users(id),
                card_id INTEGER REFERENCES cards(id),
                count INTEGER NOT NULL CHECK (count >= 0),
                PRIMARY KEY(user_id, card_id)
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                user_id INTEGER REFERENCES users(id),
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                deadline REAL NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                started_at REAL
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER REFERENCES users(id),
                receiver_id INTEGER REFERENCES users(id),
                sender_cards TEXT NOT NULL,
                receiver_cards TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                updated_at REAL
            )
        ''')

        c.execute('CREATE INDEX IF NOT EXISTS idx_inventory_user ON inventory(user_id)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_sessions_user_kind ON sessions(user_id, kind, done)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_trades_users ON trades(sender_id, receiver_id, status)')

        # --- Импорт карт ---
        cards_dir = CONTENT_DIR / 'cards'
        cards_dir.mkdir(parents=True, exist_ok=True)

        all_cards = []
        card_id = 1
        for file_path in sorted(cards_dir.glob('*.json')):
            default_anime = file_path.stem.capitalize()
            try:
                cards_data = json.loads(file_path.read_text(encoding='utf-8'))
                for card in cards_data:
                    rarity = card.get('rarity')
                    if rarity not in POINTS:
                        raise ValueError(f"Неизвестная редкость '{rarity}' в {file_path.name}")
                    anime_name = card.get('anime_title') or default_anime
                    all_cards.append({
                        'id': card_id,
                        'anime': anime_name,
                        'name': card['name'],
                        'rarity': rarity,
                        'image': card.get('image', ''),
                    })
                    card_id += 1
            except Exception as e:
                log.error(f"Ошибка чтения {file_path.name}: {e}")

        for card in all_cards:
            c.execute(
                '''INSERT INTO cards (id, anime, name, rarity, image)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     anime=excluded.anime, name=excluded.name,
                     rarity=excluded.rarity, image=excluded.image''',
                (card['id'], card['anime'], card['name'], card['rarity'], card['image'])
            )
        log.info(f"Загружено карт: {len(all_cards)}")


# ============================================================
# LIFESPAN
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    if not DEV_MODE and not BOT_TOKEN:
        raise RuntimeError('Укажите BOT_TOKEN в .env или включите DEV_MODE')
    initialize()
    yield


app = FastAPI(lifespan=lifespan, title='AniDeck')
app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_methods=['*'],
    allow_headers=['*'],
)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')


# ============================================================
# УТИЛИТЫ
# ============================================================
@app.get('/')
def index():
    return FileResponse(BASE / 'static' / 'index.html')


def identity(authorization: Optional[str]) -> dict:
    if authorization == 'dev' and DEV_MODE:
        return {'id': 1, 'first_name': 'Тестовый игрок', 'username': 'testuser', 'photo_url': ''}

    if not authorization or not authorization.startswith('tma '):
        raise HTTPException(401, 'Открой приложение через Telegram')

    try:
        raw = authorization[4:]
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError('Дублирующиеся параметры')

        received_hash = data.pop('hash')
        check_str = '\n'.join(f'{k}={v}' for k, v in sorted(data.items()))
        secret = hmac.new(b'WebAppData', BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check_str.encode(), hashlib.sha256).hexdigest()

        auth_date = int(data['auth_date'])
        age = time.time() - auth_date
        if not hmac.compare_digest(received_hash, expected):
            raise ValueError('Неверная подпись')
        if not (-30 <= age <= 86400):
            raise ValueError('InitData устарела')

        user = json.loads(data['user'])
        if not isinstance(user.get('id'), int) or isinstance(user['id'], bool):
            raise ValueError('Некорректный user.id')

        user.setdefault('photo_url', '')
        user.setdefault('username', '')
        return user
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
        log.warning(f"Auth failed: {e}")
        raise HTTPException(401, 'Вход недействителен. Переоткрой приложение.')


def ensure_user(c, tg_user: dict) -> int:
    uid = tg_user['id']
    name = str(tg_user.get('first_name') or 'Игрок')[:MAX_USERNAME_LEN]
    photo = str(tg_user.get('photo_url', ''))[:500]
    username = str(tg_user.get('username', ''))[:MAX_USERNAME_LEN]
    c.execute(
        '''INSERT INTO users(id, name, photo_url, username)
           VALUES(?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             name=excluded.name,
             photo_url=excluded.photo_url,
             username=excluded.username''',
        (uid, name, photo, username)
    )
    return uid


def card_dict(row) -> dict:
    d = dict(row)
    d['points'] = POINTS.get(d['rarity'], 0)
    return d


def pick_random_card(c, rarity: Optional[str] = None):
    if rarity:
        card = c.execute(
            'SELECT * FROM cards WHERE rarity=? ORDER BY RANDOM() LIMIT 1',
            (rarity,)
        ).fetchone()
        if not card:
            raise HTTPException(503, f'Нет карт редкости "{rarity}" в каталоге')
        return card

    rows = c.execute('SELECT rarity, COUNT(*) AS n FROM cards GROUP BY rarity').fetchall()
    counts = {r['rarity']: r['n'] for r in rows}
    pool = [(r, w) for r, w in DROP_WEIGHTS.items() if w > 0 and counts.get(r, 0) > 0]
    if not pool:
        raise HTTPException(503, 'Каталог карт пуст')
    rarities, weights = zip(*pool)
    chosen_rarity = random.choices(rarities, weights=weights, k=1)[0]
    card = c.execute(
        'SELECT * FROM cards WHERE rarity=? ORDER BY RANDOM() LIMIT 1',
        (chosen_rarity,)
    ).fetchone()
    return card


def grant_card(c, uid: int, card_id: int, amount: int = 1):
    c.execute(
        '''INSERT INTO inventory(user_id, card_id, count) VALUES(?,?,?)
           ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + ?''',
        (uid, card_id, amount, amount)
    )


def deduct_card(c, uid: int, card_id: int, amount: int = 1) -> bool:
    c.execute(
        'UPDATE inventory SET count = count - ? WHERE user_id=? AND card_id=? AND count >= ?',
        (amount, uid, card_id, amount)
    )
    remaining = c.execute(
        'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
        (uid, card_id)
    ).fetchone()
    return remaining is not None and remaining['count'] >= 0


def get_locked_cards(c, uid: int, exclude_trade_id: Optional[int] = None) -> dict:
    q = '''
        SELECT sender_cards, receiver_cards, sender_id, receiver_id
        FROM trades
        WHERE (sender_id=? OR receiver_id=?) AND status IN ('pending', 'waiting_confirm')
    '''
    params = [uid, uid]
    if exclude_trade_id is not None:
        q += ' AND id != ?'
        params.append(exclude_trade_id)
    rows = c.execute(q, params).fetchall()

    locked = Counter()
    for t in rows:
        if t['sender_id'] == uid and t['sender_cards']:
            for cid in t['sender_cards'].split(','):
                if cid:
                    locked[int(cid)] += 1
        if t['receiver_id'] == uid and t['receiver_cards']:
            for cid in t['receiver_cards'].split(','):
                if cid:
                    locked[int(cid)] += 1
    return dict(locked)


def cleanup_old_sessions(c):
    c.execute('DELETE FROM sessions WHERE deadline < ?', (time.time() - 86400,))


# ============================================================
# ПРОФИЛЬ / КОЛЛЕКЦИЯ
# ============================================================
@app.get('/api/me')
def me(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        tg_user = identity(authorization)
        uid = ensure_user(c, tg_user)

        user_row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        cards = [
            card_dict(r) for r in c.execute(
                '''SELECT cards.*, COALESCE(inventory.count, 0) AS count
                   FROM cards
                   LEFT JOIN inventory ON cards.id = inventory.card_id AND inventory.user_id = ?
                   ORDER BY cards.id''',
                (uid,)
            )
        ]

        rating_query = '''
            SELECT u.id,
                   SUM(CASE cards.rarity
                       WHEN 'Обычная' THEN 100 WHEN 'Необычная' THEN 250
                       WHEN 'Редкая' THEN 500 WHEN 'Эпическая' THEN 750
                       WHEN 'Легендарная' THEN 1000 WHEN 'Мифическая' THEN 2500
                       ELSE 0 END * inv.count) AS total_rating
            FROM users u
            JOIN inventory inv ON u.id = inv.user_id
            JOIN cards ON inv.card_id = cards.id
            GROUP BY u.id HAVING total_rating > 0
            ORDER BY total_rating DESC
        '''
        all_users = c.execute(rating_query).fetchall()
        rank = len(all_users) + 1
        for i, row in enumerate(all_users):
            if row['id'] == uid:
                rank = i + 1
                break

        last_puzzle = c.execute(
            'SELECT started_at FROM sessions WHERE user_id=? AND kind=? AND done=1 ORDER BY started_at DESC LIMIT 1',
            (uid, 'puzzle')
        ).fetchone()
        last_quotes = c.execute(
            'SELECT started_at FROM sessions WHERE user_id=? AND kind=? AND done=1 ORDER BY started_at DESC LIMIT 1',
            (uid, 'quotes')
        ).fetchone()
        puzzle_at = (last_puzzle['started_at'] + PUZZLE_COOLDOWN) if last_puzzle and last_puzzle['started_at'] else 0
        quotes_at = (last_quotes['started_at'] + QUOTES_COOLDOWN) if last_quotes and last_quotes['started_at'] else 0

        return {
            'name': user_row['name'],
            'photo_url': tg_user.get('photo_url', ''),
            'username': tg_user.get('username', ''),
            'dev': DEV_MODE,
            'rating': sum(x['count'] * x['points'] for x in cards),
            'rank': rank,
            'total': sum(x['count'] for x in cards),
            'unique': sum(1 for x in cards if x['count'] > 0),
            'cards': cards,
            'free_at': user_row['last_free'] + FREE_SECONDS,
            'puzzle_at': puzzle_at,
            'quotes_at': quotes_at,
            'server_time': time.time(),
            'locked_cards': get_locked_cards(c, uid),
        }


@app.get('/api/leaderboard')
def leaderboard(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        rows = c.execute('''
            SELECT u.id, u.name, u.username, u.photo_url,
                   SUM(CASE cards.rarity
                       WHEN 'Обычная' THEN 100 WHEN 'Необычная' THEN 250
                       WHEN 'Редкая' THEN 500 WHEN 'Эпическая' THEN 750
                       WHEN 'Легендарная' THEN 1000 WHEN 'Мифическая' THEN 2500
                       ELSE 0 END * inv.count) AS rating
            FROM users u
            JOIN inventory inv ON u.id = inv.user_id
            JOIN cards ON inv.card_id = cards.id
            GROUP BY u.id HAVING rating > 0
            ORDER BY rating DESC LIMIT 10
        ''').fetchall()

        result = []
        for i, row in enumerate(rows):
            result.append({
                'rank': i + 1,
                'id': row['id'],
                'name': row['name'],
                'photo_url': row['photo_url'] or '',
                'username': row['username'] or '',
                'rating': row['rating'],
                'is_me': row['id'] == uid,
            })
        return {'leaderboard': result}


@app.get('/api/profile/{user_id}')
def get_profile(user_id: int, authorization: Optional[str] = Header(default=None)):
    with db() as c:
        ensure_user(c, identity(authorization))
        user_row = c.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if not user_row:
            raise HTTPException(404, 'Игрок не найден')

        cards = [
            card_dict(r) for r in c.execute(
                '''SELECT cards.*, COALESCE(inventory.count, 0) AS count
                   FROM cards
                   LEFT JOIN inventory ON cards.id = inventory.card_id AND inventory.user_id = ?''',
                (user_id,)
            )
        ]
        total_rating = sum(x['count'] * x['points'] for x in cards)
        unique_cards = sum(1 for x in cards if x['count'] > 0)

        anime_stats = {}
        for card in cards:
            a = card['anime']
            if a not in anime_stats:
                anime_stats[a] = {'total': 0, 'collected': 0, 'owned_count': 0}
            anime_stats[a]['total'] += 1
            if card['count'] > 0:
                anime_stats[a]['collected'] += 1
                anime_stats[a]['owned_count'] += card['count']

        total_animes = len(anime_stats)
        collected_animes = sum(1 for s in anime_stats.values() if s['collected'] == s['total'])

        favorite_anime = 'Нет карт'
        max_owned = 0
        for anime, stats in anime_stats.items():
            if stats['owned_count'] > max_owned:
                max_owned = stats['owned_count']
                favorite_anime = anime

        showcase = []
        for slot in ('showcase_1', 'showcase_2', 'showcase_3'):
            cid = user_row[slot]
            if cid:
                card = next((c for c in cards if c['id'] == cid and c['count'] > 0), None)
                showcase.append(card)
            else:
                showcase.append(None)

        return {
            'id': user_row['id'],
            'name': user_row['name'],
            'username': user_row['username'] or '',
            'photo_url': user_row['photo_url'] or '',
            'rating': total_rating,
            'unique_cards': unique_cards,
            'total_cards': len(cards),
            'animes': collected_animes,
            'total_animes': total_animes,
            'favorite_anime': favorite_anime,
            'showcase': showcase,
        }


@app.post('/api/profile/showcase')
def save_showcase(body: dict, authorization: Optional[str] = Header(default=None)):
    card_ids = body.get('card_ids', [])
    if not isinstance(card_ids, list) or len(card_ids) != 3:
        raise HTTPException(400, 'Нужно передать ровно 3 элемента (ID карты или null)')

    with db() as c:
        uid = ensure_user(c, identity(authorization))
        for cid in card_ids:
            if cid is not None:
                if not isinstance(cid, int):
                    raise HTTPException(400, 'ID карты должен быть числом')
                inv = c.execute(
                    'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                    (uid, cid)
                ).fetchone()
                if not inv or inv['count'] < 1:
                    raise HTTPException(400, f'У вас нет карты #{cid}')

        c.execute(
            'UPDATE users SET showcase_1=?, showcase_2=?, showcase_3=? WHERE id=?',
            (card_ids[0], card_ids[1], card_ids[2], uid)
        )
        return {'status': 'ok'}


# ============================================================
# ПОЛУЧЕНИЕ КАРТ
# ============================================================
@app.post('/api/free')
def free(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        last = c.execute('SELECT last_free FROM users WHERE id=?', (uid,)).fetchone()[0]
        now = time.time()
        if now < last + FREE_SECONDS:
            raise HTTPException(429, 'Бесплатная карта пока недоступна')

        card = pick_random_card(c)
        grant_card(c, uid, card['id'])
        c.execute('UPDATE users SET last_free=? WHERE id=?', (now, uid))
        return {'card': card_dict(card)}


# ============================================================
# ЦИТАТЫ
# ============================================================
def build_questions(c) -> list:
    items = json.loads((CONTENT_DIR / 'quotes.json').read_text(encoding='utf-8'))
    if len(items) < 3:
        raise HTTPException(503, 'Нужно минимум 3 вопроса в quotes.json')

    selected = random.sample(items, 3)
    result = []

    for q in selected:
        options = q.get('options', [])
        correct_idx = q.get('correct')
        if not options or correct_idx is None or not (0 <= correct_idx < len(options)):
            raise HTTPException(503, f"Неверный формат вопроса: {q.get('text', '')[:40]}")

        correct_answer = options[correct_idx]

        anime_row = c.execute('SELECT anime FROM cards WHERE name=? LIMIT 1', (correct_answer,)).fetchone()
        if anime_row:
            anime_name = anime_row['anime']
            wrong_pool = [
                r['name'] for r in c.execute(
                    'SELECT DISTINCT name FROM cards WHERE anime=? AND name!=?',
                    (anime_name, correct_answer)
                ).fetchall()
            ]
        else:
            wrong_pool = [
                r['name'] for r in c.execute(
                    'SELECT DISTINCT name FROM cards WHERE name!=?',
                    (correct_answer,)
                ).fetchall()
            ]

        # Убираем дубликаты
        wrong_pool = list(dict.fromkeys(wrong_pool))

        # Если мало персонажей — дополняем заглушками
        fallback_idx = 0
        while len(wrong_pool) < 3:
            wrong_pool.append(f'Персонаж #{fallback_idx + 1}')
            fallback_idx += 1

        wrong_answers = random.sample(wrong_pool, 3)
        new_options = [correct_answer] + wrong_answers
        random.shuffle(new_options)
        new_correct = new_options.index(correct_answer)

        result.append({
            'text': q['text'],
            'options': new_options,
            'correct': new_correct,
        })
    return result


def public_session(s) -> dict:
    state = json.loads(s['state'])
    result = {
        'id': s['id'],
        'kind': s['kind'],
        'deadline': s['deadline'],
        'server_time': time.time(),
    }
    if s['kind'] == 'quotes':
        q = state['questions'][state['round']]
        result.update(
            round=state['round'] + 1,
            text=q['text'],
            options=q['options'],
        )
    return result


@app.post('/api/game/quotes/start')
def start_quotes(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))

        last_q = c.execute(
            '''SELECT started_at FROM sessions
               WHERE user_id=? AND kind=? AND done=1
               ORDER BY started_at DESC LIMIT 1''',
            (uid, 'quotes')
        ).fetchone()
        if last_q and last_q['started_at'] and time.time() < last_q['started_at'] + QUOTES_COOLDOWN:
            raise HTTPException(429, 'Цитаты пока недоступны')

        cleanup_old_sessions(c)
        c.execute(
            '''UPDATE sessions SET done=1, started_at=?
               WHERE user_id=? AND kind=? AND done=0''',
            (time.time(), uid, 'quotes')
        )

        state = {'round': 0, 'questions': build_questions(c)}
        sid = secrets.token_urlsafe(24)
        now = time.time()
        deadline = now + 15
        c.execute(
            '''INSERT INTO sessions (id, user_id, kind, state, deadline, done, started_at)
               VALUES(?,?,?,?,?,0,?)''',
            (sid, uid, 'quotes', json.dumps(state, ensure_ascii=False), deadline, now)
        )
        return public_session(c.execute('SELECT * FROM sessions WHERE id=?', (sid,)).fetchone())


@app.post('/api/game/quotes/cancel')
def cancel_quotes(body: dict, authorization: Optional[str] = Header(default=None)):
    session_id = body.get('session_id')
    if not session_id:
        raise HTTPException(400, 'session_id обязателен')
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        c.execute(
            '''UPDATE sessions SET done=1, started_at=?
               WHERE id=? AND user_id=? AND done=0''',
            (time.time(), session_id, uid)
        )
        return {'status': 'cancelled'}


class Answer(BaseModel):
    session_id: str = Field(max_length=100)
    choice: int = Field(ge=0, le=3)
    round: int = Field(default=1, ge=1, le=3)


@app.post('/api/game/answer')
def answer(body: Answer, authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        s = c.execute(
            'SELECT * FROM sessions WHERE id=? AND user_id=?',
            (body.session_id, uid)
        ).fetchone()
        if not s or s['done']:
            raise HTTPException(409, 'Попытка уже завершена. Начни новую игру.')

        state = json.loads(s['state'])
        if time.time() > s['deadline']:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id']))
            return {'status': 'lost', 'reason': 'Время вышло'}

        if body.round != state['round'] + 1:
            raise HTTPException(409, 'Этот раунд уже обработан. Открой игру заново.')

        q = state['questions'][state['round']]
        if body.choice != q['correct']:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id']))
            return {'status': 'lost', 'reason': 'Неверный ответ', 'correct': q['options'][q['correct']]}

        if state['round'] == 2:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id']))
            card = pick_random_card(c)
            grant_card(c, uid, card['id'])
            return {'status': 'won', 'card': card_dict(card)}

        state['round'] += 1
        c.execute(
            'UPDATE sessions SET state=?, deadline=? WHERE id=?',
            (json.dumps(state, ensure_ascii=False), time.time() + 15, s['id'])
        )
        return {
            'status': 'next',
            'session': public_session(c.execute('SELECT * FROM sessions WHERE id=?', (s['id'],)).fetchone())
        }


# ============================================================
# ПАЗЛ
# ============================================================
class PuzzleStart(BaseModel):
    level: int = 1


@app.post('/api/game/puzzle/start')
def start_puzzle(body: PuzzleStart = None, authorization: Optional[str] = Header(default=None)):
    if body is None:
        body = PuzzleStart(level=1)

    with db() as c:
        uid = ensure_user(c, identity(authorization))

        last_p = c.execute(
            '''SELECT started_at FROM sessions
               WHERE user_id=? AND kind=? AND done=1
               ORDER BY started_at DESC LIMIT 1''',
            (uid, 'puzzle')
        ).fetchone()
        if last_p and last_p['started_at'] and time.time() < last_p['started_at'] + PUZZLE_COOLDOWN:
            raise HTTPException(429, 'Пазл пока недоступен')

        cleanup_old_sessions(c)
        c.execute(
            'UPDATE sessions SET done=1, started_at=? WHERE user_id=? AND kind=? AND done=0',
            (time.time(), uid, 'puzzle')
        )

        available = c.execute('SELECT * FROM cards WHERE image != ""').fetchall()
        if not available:
            raise HTTPException(404, 'Нет карт с картинками в базе')

        weights = [DROP_WEIGHTS.get(card['rarity'], 1) for card in available]
        card = random.choices(available, weights=weights, k=1)[0]

        pieces_map = {
            'Обычная': 3, 'Необычная': 3, 'Редкая': 3,
            'Эпическая': 4, 'Легендарная': 5, 'Мифическая': 5,
        }
        grid_size = pieces_map.get(card['rarity'], 3)

        img_path = BASE / card['image'].lstrip('/')
        if not img_path.exists():
            raise HTTPException(404, f"Файл не найден: {card['image']}")

        try:
            img = Image.open(img_path).convert('RGBA')
            w, h = img.size
            min_dim = min(w, h)
            img = img.crop(((w - min_dim) / 2, (h - min_dim) / 2,
                            (w + min_dim) / 2, (h + min_dim) / 2))
            img = img.resize((600, 600), Image.Resampling.LANCZOS)

            piece_w = 600 // grid_size
            piece_h = 600 // grid_size
            pieces_b64 = []
            for r in range(grid_size):
                for ci in range(grid_size):
                    box = (ci * piece_w, r * piece_h, (ci + 1) * piece_w, (r + 1) * piece_h)
                    piece = img.crop(box)
                    buf = io.BytesIO()
                    piece.save(buf, format='WEBP', quality=80, method=6)
                    pieces_b64.append(f"data:image/webp;base64,{base64.b64encode(buf.getvalue()).decode()}")
        except Exception as e:
            log.error(f"Ошибка обработки изображения {card['image']}: {e}")
            raise HTTPException(500, 'Ошибка генерации пазла')

        shuffled = list(range(grid_size * grid_size))
        random.shuffle(shuffled)

        # ВАЖНО: НЕ храним pieces в БД — только в ответе
        state = {'card_id': card['id'], 'grid_size': grid_size}
        sid = secrets.token_urlsafe(24)
        now = time.time()
        time_limit = 30 if grid_size <= 3 else (60 if grid_size == 4 else 90)
        deadline = now + time_limit

        c.execute(
            '''INSERT INTO sessions (id, user_id, kind, state, deadline, done, started_at)
               VALUES(?,?,?,?,?,0,?)''',
            (sid, uid, 'puzzle', json.dumps(state), deadline, now)
        )

        return {
            'session_id': sid,
            'pieces': pieces_b64,
            'shuffled_order': shuffled,
            'grid_size': grid_size,
            'deadline': deadline,
            'server_time': time.time(),
        }


@app.post('/api/game/puzzle/finish')
def finish_puzzle(body: dict, authorization: Optional[str] = Header(default=None)):
    session_id = body.get('session_id')
    if not session_id:
        raise HTTPException(400, 'session_id обязателен')
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        s = c.execute(
            'SELECT * FROM sessions WHERE id=? AND user_id=? AND done=0',
            (session_id, uid)
        ).fetchone()
        if not s:
            raise HTTPException(404, 'Сессия не найдена')

        if time.time() > s['deadline']:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id']))
            raise HTTPException(408, 'Время вышло')

        state = json.loads(s['state'])
        card_id = state['card_id']
        c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id']))

        card = c.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone()
        if not card:
            raise HTTPException(404, 'Карта не найдена')

        grant_card(c, uid, card_id)
        return {'status': 'won', 'card': card_dict(card)}


@app.post('/api/game/puzzle/cancel')
def cancel_puzzle(body: dict, authorization: Optional[str] = Header(default=None)):
    session_id = body.get('session_id')
    if not session_id:
        raise HTTPException(400, 'session_id обязателен')
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        c.execute(
            'UPDATE sessions SET done=1, started_at=? WHERE id=? AND user_id=?',
            (time.time(), session_id, uid)
        )
        return {'status': 'cancelled'}


# ============================================================
# КРАФТ
# ============================================================
class CraftRequest(BaseModel):
    card_ids: list[int]
    target_rarity: str

    @field_validator('card_ids')
    @classmethod
    def validate_card_ids(cls, v):
        if len(v) > MAX_CRAFT_CARDS:
            raise ValueError(f'Слишком много карт (макс. {MAX_CRAFT_CARDS})')
        return v


@app.post('/api/craft')
def craft(body: CraftRequest, authorization: Optional[str] = Header(default=None)):
    if body.target_rarity not in CRAFT_RECIPES:
        raise HTTPException(400, 'Такого рецепта не существует')
    recipe = CRAFT_RECIPES[body.target_rarity]
    source_rarity = recipe['from']
    amount_needed = recipe['amount']

    if len(body.card_ids) != amount_needed:
        raise HTTPException(400, f'Нужно выбрать ровно {amount_needed} карт')

    with db() as c:
        uid = ensure_user(c, identity(authorization))
        counts = Counter(body.card_ids)

        for card_id, req_count in counts.items():
            card = c.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone()
            if not card or card['rarity'] != source_rarity:
                raise HTTPException(400, f'Карта #{card_id} не подходит для этого рецепта')
            inv = c.execute(
                'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                (uid, card_id)
            ).fetchone()
            if not inv or inv['count'] < req_count + 1:
                raise HTTPException(400, 'Нельзя сдавать последнюю копию карты (только повторки)')

        for card_id in body.card_ids:
            deduct_card(c, uid, card_id)

        new_card = pick_random_card(c, rarity=body.target_rarity)
        grant_card(c, uid, new_card['id'])
        return {'status': 'ok', 'card': card_dict(new_card)}


# ============================================================
# ПРОМОКОДЫ (ИСПРАВЛЕНА УЯЗВИМОСТЬ LIKE)
# ============================================================
class PromoRequest(BaseModel):
    code: str = Field(max_length=MAX_PROMO_CODE_LEN)


@app.post('/api/promo')
def apply_promo(body: PromoRequest, authorization: Optional[str] = Header(default=None)):
    code = body.code.strip().upper()
    if not code:
        raise HTTPException(400, 'Пустой промокод')

    with db() as c:
        uid = ensure_user(c, identity(authorization))

        promo_path = CONTENT_DIR / 'promos.json'
        if not promo_path.exists():
            raise HTTPException(404, 'Промокоды пока не настроены')

        promos = json.loads(promo_path.read_text(encoding='utf-8'))
        if code not in promos:
            raise HTTPException(400, 'Неверный или устаревший промокод')

        promo_data = promos[code]

        # ИСПРАВЛЕНО: точное сравнение, не LIKE
        user_row = c.execute('SELECT promo_activated FROM users WHERE id=?', (uid,)).fetchone()
        activated = [x for x in str(user_row['promo_activated'] or '').split(',') if x]
        if code in activated:
            raise HTTPException(400, 'Вы уже активировали этот промокод')

        max_uses = promo_data.get('max_uses', 0)
        if max_uses > 0:
            uses = 0
            for row in c.execute('SELECT promo_activated FROM users').fetchall():
                user_codes = [x for x in str(row['promo_activated'] or '').split(',') if x]
                if code in user_codes:
                    uses += 1
            if uses >= max_uses:
                raise HTTPException(400, 'У этого промокода закончились активации')

        cards_to_give = []

        if 'anime' in promo_data:
            target_anime = promo_data['anime']
            for card_row in c.execute('SELECT * FROM cards WHERE anime=?', (target_anime,)).fetchall():
                grant_card(c, uid, card_row['id'])
                cards_to_give.append(card_dict(card_row))

        elif 'cards' in promo_data:
            for spec in promo_data['cards']:
                rarity = spec['rarity']
                amount = int(spec.get('amount', 1))
                for _ in range(amount):
                    card_row = pick_random_card(c, rarity=rarity)
                    grant_card(c, uid, card_row['id'])
                    cards_to_give.append(card_dict(card_row))

        elif 'rating' in promo_data:
            amount = int(promo_data['rating']) // POINTS['Обычная']
            for _ in range(max(1, amount)):
                card_row = pick_random_card(c, rarity='Обычная')
                grant_card(c, uid, card_row['id'])
                cards_to_give.append(card_dict(card_row))

        activated.append(code)
        c.execute(
            'UPDATE users SET promo_activated=? WHERE id=?',
            (','.join(activated), uid)
        )
        return {
            'status': 'ok',
            'message': 'Промокод активирован!',
            'cards': cards_to_give,
        }


# ============================================================
# ОБМЕНЫ
# ============================================================
class TradeCreate(BaseModel):
    receiver_username: str
    sender_cards: list[int]

    @field_validator('sender_cards')
    @classmethod
    def validate_sender_cards(cls, v):
        if not v:
            raise ValueError('Выберите хотя бы одну карту')
        if len(v) > MAX_TRADE_CARDS:
            raise ValueError(f'Максимум {MAX_TRADE_CARDS} карт за обмен')
        return v


class TradeAnswer(BaseModel):
    trade_id: int
    receiver_cards: list[int]

    @field_validator('receiver_cards')
    @classmethod
    def validate_receiver_cards(cls, v):
        if not v:
            raise ValueError('Выберите хотя бы одну карту')
        if len(v) > MAX_TRADE_CARDS:
            raise ValueError(f'Максимум {MAX_TRADE_CARDS} карт за обмен')
        return v


@app.post('/api/trades/create')
def create_trade(body: TradeCreate, authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        search = body.receiver_username.strip().lstrip('@').lower()
        if not search:
            raise HTTPException(400, 'Укажите username получателя')

        receiver = c.execute(
            'SELECT id, name FROM users WHERE LOWER(username) = ?',
            (search,)
        ).fetchone()
        if not receiver:
            raise HTTPException(404, f'Игрок @{search} не найден')
        if receiver['id'] == uid:
            raise HTTPException(400, 'Нельзя обмениваться с самим собой')

        locked = get_locked_cards(c, uid)
        for card_id in body.sender_cards:
            inv = c.execute(
                'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                (uid, card_id)
            ).fetchone()
            owned = inv['count'] if inv else 0
            in_trades = locked.get(card_id, 0)
            if owned - in_trades < 1:
                raise HTTPException(400, f'Карта #{card_id} недоступна (уже в обмене или её нет)')

        cards_str = ','.join(map(str, body.sender_cards))
        c.execute(
            '''INSERT INTO trades (sender_id, receiver_id, sender_cards, status, created_at)
               VALUES (?, ?, ?, 'pending', ?)''',
            (uid, receiver['id'], cards_str, time.time())
        )
        return {'status': 'ok'}


@app.get('/api/trades/incoming')
def incoming_trades(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        rows = c.execute(
            '''SELECT t.id AS trade_id, u.name AS sender_name,
                      u.username AS sender_username, u.photo_url AS sender_photo,
                      t.sender_cards
               FROM trades t JOIN users u ON t.sender_id = u.id
               WHERE t.receiver_id = ? AND t.status = 'pending'
               ORDER BY t.created_at DESC''',
            (uid,)
        ).fetchall()

        result = []
        for r in rows:
            d = dict(r)
            cards_info = []
            for cid in d['sender_cards'].split(','):
                if cid:
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card:
                        cards_info.append(card_dict(card))
            d['cards'] = cards_info
            del d['sender_cards']
            result.append(d)
        return {'trades': result}


@app.post('/api/trades/answer')
def answer_trade(body: TradeAnswer, authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        trade = c.execute(
            'SELECT * FROM trades WHERE id=? AND receiver_id=? AND status="pending"',
            (body.trade_id, uid)
        ).fetchone()
        if not trade:
            raise HTTPException(404, 'Обмен не найден или уже обработан')

        locked = get_locked_cards(c, uid, exclude_trade_id=body.trade_id)
        for card_id in body.receiver_cards:
            if locked.get(card_id, 0) > 0:
                raise HTTPException(400, f'Карта #{card_id} уже в другом обмене')
            inv = c.execute(
                'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                (uid, card_id)
            ).fetchone()
            if not inv or inv['count'] < 1:
                raise HTTPException(400, f'У вас нет карты #{card_id}')

        receiver_cards_str = ','.join(map(str, body.receiver_cards))
        c.execute(
            '''UPDATE trades SET status='waiting_confirm', receiver_cards=?, updated_at=?
               WHERE id=?''',
            (receiver_cards_str, time.time(), body.trade_id)
        )
        return {'status': 'ok'}


@app.post('/api/trades/confirm')
def confirm_trade(body: dict, authorization: Optional[str] = Header(default=None)):
    trade_id = body.get('trade_id')
    if not trade_id:
        raise HTTPException(400, 'trade_id обязателен')

    with db() as c:
        uid = ensure_user(c, identity(authorization))
        trade = c.execute(
            'SELECT * FROM trades WHERE id=? AND sender_id=? AND status="waiting_confirm"',
            (trade_id, uid)
        ).fetchone()
        if not trade:
            raise HTTPException(404, 'Обмен не найден или уже обработан')

        sender_ids = [int(x) for x in trade['sender_cards'].split(',') if x]
        receiver_ids = [int(x) for x in trade['receiver_cards'].split(',') if x]

        # Атомарная проверка наличия карт
        for cid in sender_ids:
            inv = c.execute(
                'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                (trade['sender_id'], cid)
            ).fetchone()
            if not inv or inv['count'] < 1:
                raise HTTPException(400, f'У отправителя больше нет карты #{cid}')

        for cid in receiver_ids:
            inv = c.execute(
                'SELECT count FROM inventory WHERE user_id=? AND card_id=?',
                (trade['receiver_id'], cid)
            ).fetchone()
            if not inv or inv['count'] < 1:
                raise HTTPException(400, f'У получателя больше нет карты #{cid}')

        # Атомарный перенос
        for cid in sender_ids:
            deduct_card(c, trade['sender_id'], cid)
            grant_card(c, trade['receiver_id'], cid)
        for cid in receiver_ids:
            deduct_card(c, trade['receiver_id'], cid)
            grant_card(c, trade['sender_id'], cid)

        c.execute(
            'UPDATE trades SET status="accepted", updated_at=? WHERE id=?',
            (time.time(), trade_id)
        )
        return {'status': 'ok'}


@app.post('/api/trades/decline')
def decline_trade(body: dict, authorization: Optional[str] = Header(default=None)):
    trade_id = body.get('trade_id')
    if not trade_id:
        raise HTTPException(400, 'trade_id обязателен')

    with db() as c:
        uid = ensure_user(c, identity(authorization))
        trade = c.execute('SELECT * FROM trades WHERE id=?', (trade_id,)).fetchone()
        if not trade:
            return {'status': 'ok'}

        if trade['sender_id'] == uid and trade['status'] in ('pending', 'waiting_confirm'):
            c.execute(
                'UPDATE trades SET status="declined", updated_at=? WHERE id=?',
                (time.time(), trade_id)
            )
            return {'status': 'ok'}

        if trade['receiver_id'] == uid and trade['status'] == 'pending':
            c.execute(
                'UPDATE trades SET status="declined", updated_at=? WHERE id=?',
                (time.time(), trade_id)
            )
            return {'status': 'ok'}

        raise HTTPException(400, 'Вы не можете отменить этот обмен на данном этапе')


def _enrich_trades(c, rows, uid):
    result = []
    for r in rows:
        d = dict(r)
        d['is_sender'] = (d['sender_id'] == uid)
        d['sender_cards_info'] = []
        if d['sender_cards']:
            for cid in d['sender_cards'].split(','):
                if cid:
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card:
                        d['sender_cards_info'].append(card_dict(card))
        d['receiver_cards_info'] = []
        if d['receiver_cards']:
            for cid in d['receiver_cards'].split(','):
                if cid:
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card:
                        d['receiver_cards_info'].append(card_dict(card))
        result.append(d)
    return result


@app.get('/api/trades/active')
def get_active_trades(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        rows = c.execute(
            '''SELECT t.*,
                      u1.name AS sender_name, u1.username AS sender_username,
                      u2.name AS receiver_name, u2.username AS receiver_username
               FROM trades t
               JOIN users u1 ON t.sender_id = u1.id
               JOIN users u2 ON t.receiver_id = u2.id
               WHERE (t.sender_id=? OR t.receiver_id=?)
                 AND t.status IN ('pending', 'waiting_confirm')
               ORDER BY t.updated_at DESC, t.created_at DESC''',
            (uid, uid)
        ).fetchall()
        return {'trades': _enrich_trades(c, rows, uid)}


@app.get('/api/trades/history')
def get_trade_history(authorization: Optional[str] = Header(default=None)):
    with db() as c:
        uid = ensure_user(c, identity(authorization))
        rows = c.execute(
            '''SELECT t.*,
                      u1.name AS sender_name, u1.username AS sender_username,
                      u2.name AS receiver_name, u2.username AS receiver_username
               FROM trades t
               JOIN users u1 ON t.sender_id = u1.id
               JOIN users u2 ON t.receiver_id = u2.id
               WHERE (t.sender_id=? OR t.receiver_id=?)
                 AND t.status IN ('accepted', 'declined')
               ORDER BY t.updated_at DESC, t.created_at DESC
               LIMIT 30''',
            (uid, uid)
        ).fetchall()
        return {'trades': _enrich_trades(c, rows, uid)}


# ============================================================
# ОБРАБОТЧИКИ ОШИБОК
# ============================================================
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={'error': exc.detail, 'detail': exc.detail},
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    log.exception('Unhandled error')
    return JSONResponse(
        status_code=500,
        content={'error': 'Внутренняя ошибка сервера', 'detail': str(exc)},
    )


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000)