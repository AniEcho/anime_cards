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
from pathlib import Path
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager, contextmanager
from collections import Counter
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from PIL import Image

BASE = Path(__file__).resolve().parent
CONTENT_DIR = BASE / 'content'
DATA_DIR = BASE / 'data'
DATA_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE / '.env')
DEV_MODE = os.getenv('DEV_MODE', 'false').lower() == 'true'
BOT_TOKEN = os.getenv('BOT_TOKEN', '')
FREE_SECONDS = 20
PUZZLE_COOLDOWN = 15
QUOTES_COOLDOWN = 15

# Рецепты крафта: 
# Формат: 'Название результата': { 'из': 'Название исходной редкости', 'сколько': Кол-во }
CRAFT_RECIPES = {
    'Необычная': {'from': 'Обычная', 'amount': 3},
    'Редкая': {'from': 'Необычная', 'amount': 3},
    'Эпическая': {'from': 'Редкая', 'amount': 3},
    'Легендарная': {'from': 'Эпическая', 'amount': 2},
    'Мифическая': {'from': 'Легендарная', 'amount': 3}, # Изменили 5 на 3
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

@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    try:
        con.execute('BEGIN IMMEDIATE')
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def initialize():
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, last_free REAL NOT NULL DEFAULT 0)')
        try:
            c.execute('ALTER TABLE users ADD COLUMN photo_url TEXT DEFAULT ""')
        except sqlite3.OperationalError:
            pass
        try:
            c.execute('ALTER TABLE users ADD COLUMN username TEXT DEFAULT ""')
        except sqlite3.OperationalError:
            pass

        c.execute('CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY, anime TEXT NOT NULL, name TEXT NOT NULL, rarity TEXT NOT NULL, image TEXT NOT NULL)')

        c.execute('CREATE TABLE IF NOT EXISTS inventory(user_id INTEGER REFERENCES users(id), card_id INTEGER REFERENCES cards(id), count INTEGER NOT NULL, PRIMARY KEY(user_id,card_id))')
        c.execute('CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id), kind TEXT NOT NULL, state TEXT NOT NULL, deadline REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0, started_at REAL)')
        
        try:
            c.execute('ALTER TABLE users ADD COLUMN promo_activated TEXT DEFAULT ""')
        except sqlite3.OperationalError:
            pass

        try:
            c.execute('ALTER TABLE users ADD COLUMN showcase_1 INTEGER DEFAULT NULL')
        except sqlite3.OperationalError:
            pass
        try:
            c.execute('ALTER TABLE users ADD COLUMN showcase_2 INTEGER DEFAULT NULL')
        except sqlite3.OperationalError:
            pass
        try:
            c.execute('ALTER TABLE users ADD COLUMN showcase_3 INTEGER DEFAULT NULL')
        except sqlite3.OperationalError:
            pass

        try:
            c.execute('ALTER TABLE sessions ADD COLUMN started_at REAL')
        except sqlite3.OperationalError:
            pass

        # --- ТАБЛИЦА ДЛЯ ОБМЕНОВ ---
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
        # Миграция для старых баз (добавляем колонки, если их нет)
        try: c.execute('ALTER TABLE trades ADD COLUMN receiver_cards TEXT DEFAULT ""')
        except sqlite3.OperationalError: pass
        try: c.execute('ALTER TABLE trades ADD COLUMN updated_at REAL')
        except sqlite3.OperationalError: pass
        # ---------------------------

        # Читаем все JSON-файлы из папки content/cards/
        cards_dir = CONTENT_DIR / 'cards'
        cards_dir.mkdir(parents=True, exist_ok=True)
        
        all_cards = []
        card_id = 1
        
        # Проходим по всем файлам в алфавитном порядке
        for file_path in sorted(cards_dir.glob('*.json')):
            default_anime_name = file_path.stem.capitalize()
            try:
                cards_data = json.loads(file_path.read_text(encoding='utf-8'))
                for card in cards_data:
                    if card['rarity'] not in POINTS:
                        raise ValueError(f"Неизвестная редкость: {card['rarity']} в файле {file_path.name}")
                    
                    # Если в первой карте файла есть поле "anime_title", берем его. Иначе берем имя файла.
                    final_anime_name = card.get('anime_title', default_anime_name)
                    
                    all_cards.append({
                        'id': card_id,
                        'anime': final_anime_name,  # Используем красивое название
                        'name': card['name'],
                        'rarity': card['rarity'],
                        'image': card.get('image', '')
                    })
                    card_id += 1
            except Exception as e:
                print(f"Ошибка чтения {file_path.name}: {e}")

        # Сохраняем в базу
        for card in all_cards:
            c.execute(
                'INSERT INTO cards (id, anime, name, rarity, image) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET anime=excluded.anime, name=excluded.name, rarity=excluded.rarity, image=excluded.image',
                (card['id'], card['anime'], card['name'], card['rarity'], card['image'])
            )

@asynccontextmanager
async def lifespan(app):
    if not DEV_MODE and not BOT_TOKEN:
        raise RuntimeError('Set BOT_TOKEN in .env or enable DEV_MODE for localhost only')
    initialize()
    yield

app = FastAPI(lifespan=lifespan)
app.mount('/static', StaticFiles(directory=BASE/'static'), name='static')

@app.get('/')
def index():
    return FileResponse(BASE/'static'/'index.html')

def identity(authorization):
    if authorization == 'dev' and DEV_MODE:
        return {'id': 1, 'first_name': 'Тестовый игрок', 'username': 'testuser'}
    if not authorization or not authorization.startswith('tma '):
        raise HTTPException(401, 'Открой приложение через Telegram')
    try:
        pairs = parse_qsl(authorization[4:], keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError()
        received = data.pop('hash')
        check = '\n'.join(f'{k}={v}' for k,v in sorted(data.items()))
        secret = hmac.new(b'WebAppData', BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        age = time.time() - int(data['auth_date'])
        if not hmac.compare_digest(received, expected) or not -30 <= age <= 86400:
            raise ValueError()
        user = json.loads(data['user'])
        if not isinstance(user.get('id'), int) or isinstance(user['id'], bool):
            raise ValueError()
        
        if 'photo_url' not in user: user['photo_url'] = ''
        if 'username' not in user: user['username'] = ''
            
        return user
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401, 'Вход недействителен или устарел. Переоткрой приложение.')

def player(c, authorization):
    user = identity(authorization)
    name = str(user.get('first_name') or 'Игрок')[:100]
    photo = user.get('photo_url', '')
    username = str(user.get('username') or '')[:100]
    c.execute('INSERT INTO users(id,name,photo_url,username) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, photo_url=excluded.photo_url, username=excluded.username', (user['id'],name,photo,username))
    return user['id']

def card_dict(row):
    result = dict(row)
    result['points'] = POINTS[result['rarity']]
    return result

def reward(c, uid):
    rows = c.execute('SELECT rarity, COUNT(*) AS amount FROM cards GROUP BY rarity').fetchall()
    counts = {r['rarity']: r['amount'] for r in rows}
    pool = [(r, w) for r, w in DROP_WEIGHTS.items() if w > 0 and counts.get(r, 0) > 0]
    if not pool:
        raise HTTPException(503, 'Каталог карт пуст')
    rarities, weights = zip(*pool)
    rarity = random.choices(rarities, weights=weights, k=1)[0]
    card = c.execute('SELECT * FROM cards WHERE rarity=? ORDER BY RANDOM() LIMIT 1', (rarity,)).fetchone()
    c.execute('INSERT INTO inventory(user_id, card_id, count) VALUES(?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (uid, card['id']))
    return card_dict(card)

@app.get('/api/me')
def me(authorization: str | None = Header(default=None)):
    with db() as c:
        tg_user = identity(authorization)
        uid = tg_user['id']
        
        name = str(tg_user.get('first_name') or tg_user.get('username') or 'Игрок')[:100]
        c.execute('INSERT INTO users(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name', (uid, name))
        
        user_row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        cards = [card_dict(r) for r in c.execute('SELECT cards.*,COALESCE(inventory.count,0) AS count FROM cards LEFT JOIN inventory ON cards.id=inventory.card_id AND inventory.user_id=? ORDER BY cards.id', (uid,))]
        
        query = '''
            SELECT u.id, SUM(CASE cards.rarity
                WHEN 'Обычная' THEN 100 WHEN 'Необычная' THEN 250
                WHEN 'Редкая' THEN 500 WHEN 'Эпическая' THEN 750
                WHEN 'Легендарная' THEN 1000 WHEN 'Мифическая' THEN 2500
                ELSE 0 END * inv.count) as total_rating
            FROM users u JOIN inventory inv ON u.id = inv.user_id
            JOIN cards ON inv.card_id = cards.id
            GROUP BY u.id HAVING total_rating > 0
            ORDER BY total_rating DESC
        '''
        all_users = c.execute(query).fetchall()
        
        total_players_with_rating = len(all_users)
        rank = total_players_with_rating + 1 
        for i, row in enumerate(all_users):
            if row['id'] == uid:
                rank = i + 1
                break

        # Ищем самую последнюю сессию пазла (активную или завершенную — неважно)
        last_puzzle = c.execute('SELECT started_at FROM sessions WHERE user_id=? AND kind=? ORDER BY started_at DESC LIMIT 1', (uid, 'puzzle')).fetchone()
        last_quotes = c.execute('SELECT started_at FROM sessions WHERE user_id=? AND kind=? ORDER BY started_at DESC LIMIT 1', (uid, 'quotes')).fetchone()
        
        # Кулдаун пазла считается от момента СТАРТА последней сессии
        puzzle_at = (last_puzzle['started_at'] + PUZZLE_COOLDOWN) if last_puzzle and last_puzzle['started_at'] else 0
        quotes_at = (last_quotes['started_at'] + QUOTES_COOLDOWN) if last_quotes and last_quotes['started_at'] else 0

        # Считаем карты, которые сейчас находятся в активных обменах (у отправителя И у получателя)
        active_trades = c.execute('SELECT sender_cards, receiver_cards, sender_id, receiver_id FROM trades WHERE (sender_id=? OR receiver_id=?) AND status IN ("pending", "waiting_confirm")', (uid, uid)).fetchall()
        locked_cards = {}
        for t in active_trades:
            # Если мы отправитель, блокируем карты, которые мы отдали
            if t['sender_id'] == uid and t['sender_cards']:
                for cid in t['sender_cards'].split(','):
                    if cid:
                        card_id = int(cid)
                        locked_cards[card_id] = locked_cards.get(card_id, 0) + 1
            # Если мы получатель, блокируем карты, которые мы выбрали в ответ
            if t['receiver_id'] == uid and t['receiver_cards']:
                for cid in t['receiver_cards'].split(','):
                    if cid:
                        card_id = int(cid)
                        locked_cards[card_id] = locked_cards.get(card_id, 0) + 1
        
        return {
            'name': user_row['name'], 
            'photo_url': tg_user.get('photo_url', ''),
            'dev': DEV_MODE, 
            'rating': sum(x['count']*x['points'] for x in cards), 
            'rank': rank,
            'total': sum(x['count'] for x in cards), 
            'unique': sum(x['count']>0 for x in cards), 
            'cards': cards, 
            'free_at': user_row['last_free'] + FREE_SECONDS, 
            'puzzle_at': puzzle_at,
            'quotes_at': quotes_at,
            'server_time': time.time(),
            'locked_cards': locked_cards
        }

@app.get('/api/leaderboard')
def leaderboard(authorization: str | None = Header(default=None)):
    with db() as c:
        uid = player(c, authorization)
        query = '''
            SELECT u.id, u.name, u.username, u.photo_url, 
                   SUM(CASE cards.rarity
                       WHEN 'Обычная' THEN 100 WHEN 'Необычная' THEN 250
                       WHEN 'Редкая' THEN 500 WHEN 'Эпическая' THEN 750
                       WHEN 'Легендарная' THEN 1000 WHEN 'Мифическая' THEN 2500
                       ELSE 0 END * inv.count) as rating
            FROM users u JOIN inventory inv ON u.id = inv.user_id
            JOIN cards ON inv.card_id = cards.id
            GROUP BY u.id HAVING rating > 0
            ORDER BY rating DESC LIMIT 10
        '''
        rows = c.execute(query).fetchall()
        result = []
        for i, row in enumerate(rows):
            result.append({
                'rank': i + 1, 'id': row['id'], 'name': row['name'], 'photo_url': row['photo_url'] or '',
                'username': row['username'] or '',
                'rating': row['rating'], 'is_me': row['id'] == uid
            })
        return {'leaderboard': result}

@app.get('/api/profile/{user_id}')
def get_profile(user_id: int, authorization: str | None = Header(default=None)):
    with db() as c:
        # Проверяем, что тот, кто запрашивает, авторизован
        player(c, authorization)
        
        user_row = c.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if not user_row:
            raise HTTPException(404, 'Игрок не найден')
            
        # Считаем рейтинг и собираем карты для витрины
        cards = [card_dict(r) for r in c.execute('SELECT cards.*,COALESCE(inventory.count,0) AS count FROM cards LEFT JOIN inventory ON cards.id=inventory.card_id AND inventory.user_id=?', (user_id,))]
        
        total_rating = sum(x['count']*x['points'] for x in cards)
        unique_cards = sum(x['count']>0 for x in cards)
        
        # Считаем аниме
        anime_stats = {}
        for card in cards:
            if card['anime'] not in anime_stats:
                anime_stats[card['anime']] = {'total': 0, 'collected': 0}
            anime_stats[card['anime']]['total'] += 1
            if card['count'] > 0:
                anime_stats[card['anime']]['collected'] += 1
                
        total_animes = len(anime_stats)
        collected_animes = sum(1 for a in anime_stats.values() if a['collected'] == a['total'])
        
        # Любимое аниме (считаем по общему количеству карт)
        favorite_anime = "Нет карт"
        max_cards = 0
        for anime, stats in anime_stats.items():
            total_cards_in_anime = sum(c['count'] for c in cards if c['anime'] == anime)
            if total_cards_in_anime > max_cards:
                max_cards = total_cards_in_anime
                favorite_anime = anime
        
        # Собираем витрину
        showcase = []
        for slot in ['showcase_1', 'showcase_2', 'showcase_3']:
            cid = user_row[slot]
            if cid:
                # Ищем карту в уже полученном списке cards
                card = next((c for c in cards if c['id'] == cid), None)
                # ПРОВЕРКА: карта должна существовать И её должно быть больше 0 штук
                if card and card['count'] > 0: 
                    showcase.append(card)
                else:
                    showcase.append(None)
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
            'showcase': showcase
        }

@app.post('/api/profile/showcase')
def save_showcase(body: dict, authorization: str | None = Header(default=None)):
    with db() as c:
        uid = player(c, authorization)
        
        # body должен содержать card_ids: [1, 2, 3] (где null означает пустой слот)
        card_ids = body.get('card_ids', [])
        
        if len(card_ids) != 3:
            raise HTTPException(400, 'Нужно передать ровно 3 карты (или null)')
            
        # Проверяем, что у игрока есть эти карты
        for cid in card_ids:
            if cid is not None:
                inv = c.execute('SELECT count FROM inventory WHERE user_id=? AND card_id=?', (uid, cid)).fetchone()
                if not inv or inv['count'] < 1:
                    raise HTTPException(400, 'У вас нет одной из выбранных карт')
                    
        # Сохраняем
        c.execute('UPDATE users SET showcase_1=?, showcase_2=?, showcase_3=? WHERE id=?', 
                  (card_ids[0], card_ids[1], card_ids[2], uid))
                  
        return {'status': 'ok'}

@app.post('/api/free')
def free(authorization: str | None = Header(default=None)):
    with db() as c:
        uid = player(c,authorization)
        last = c.execute('SELECT last_free FROM users WHERE id=?',(uid,)).fetchone()[0]
        now = time.time()
        if now < last + FREE_SECONDS:
            raise HTTPException(429,'Бесплатная карта пока недоступна')
        result = reward(c,uid)
        c.execute('UPDATE users SET last_free=? WHERE id=?',(now,uid))
        return {'card':result}

def questions(c):
    items = json.loads((CONTENT_DIR / 'quotes.json').read_text(encoding='utf-8'))
    if len(items)<3: raise HTTPException(503,'Нужно минимум три вопроса')
    selected=[]
    for _ in range(3):
        q=secrets.choice(items)
        items.remove(q)
        if len(q['options']) < 1 or not 0<=q['correct']<len(q['options']):
            raise HTTPException(503,'Неверный формат вопроса')
        
        # 1. Берем правильный ответ из JSON
        correct_answer = q['options'][q['correct']]
        
        # 2. Собираем пул ВСЕХ персонажей из базы данных, чтобы найти неправильные
        # (Ищем персонажей из того же аниме, что и правильный ответ)
        # Получаем аниме для правильного ответа
        anime_row = c.execute('SELECT anime FROM cards WHERE name=? LIMIT 1', (correct_answer,)).fetchone()
        if anime_row:
            anime_name = anime_row['anime']
            # Берем всех персонажей из этого аниме, кроме правильного
            all_chars = c.execute('SELECT name FROM cards WHERE anime=? AND name!=?', (anime_name, correct_answer)).fetchall()
            wrong_pool = [row['name'] for row in all_chars]
        else:
            # Если вдруг персонаж не найден в базе (такое быть не должно), берем из других
            all_chars = c.execute('SELECT name FROM cards WHERE name!=?', (correct_answer,)).fetchall()
            wrong_pool = [row['name'] for row in all_chars]
        
        # Если в базе слишком мало персонажей, добиваем теми, кто есть
        while len(wrong_pool) < 3:
            wrong_pool.append(wrong_pool[0] if wrong_pool else "Неизвестный персонаж")
            
        # Выбираем 3 случайных неправильных ответа
        wrong_answers = random.sample(wrong_pool, 3)
        
        # 3. Формируем итоговый список из 4 вариантов
        new_options = [correct_answer] + wrong_answers
        
        # 4. ПЕРЕМЕШИВАЕМ их
        random.shuffle(new_options)
        
        # 5. Запоминаем новый индекс правильного ответа
        new_correct_index = new_options.index(correct_answer)
        
        # Перезаписываем объект вопроса с новыми вариантами
        q['options'] = new_options
        q['correct'] = new_correct_index
        
        selected.append(q)
    return selected

def public_session(s):
    state=json.loads(s['state'])
    result={'id':s['id'],'kind':s['kind'],'deadline':s['deadline'],'server_time':time.time()}
    if s['kind']=='quotes':
        q=state['questions'][state['round']]
        result.update(round=state['round']+1,text=q['text'],options=q['options'])
    return result

@app.post('/api/game/quotes/start')
def start_quotes(authorization: str | None = Header(default=None)):
    with db() as c:
        uid=player(c,authorization)
        
        # Проверяем кулдаун (15 секунд) по завершенным сессиям
        last_q = c.execute('SELECT started_at FROM sessions WHERE user_id=? AND kind=? AND done=1 ORDER BY started_at DESC LIMIT 1', (uid, 'quotes')).fetchone()
        if last_q and last_q['started_at'] and time.time() < last_q['started_at'] + QUOTES_COOLDOWN:
            raise HTTPException(429, 'Цитаты пока недоступны')
            
        # Очищаем старые сессии (старше 24 часов)
        c.execute('DELETE FROM sessions WHERE deadline < ?',(time.time()-86400,))
        
        # Находим активную сессию, если она есть (принудительно закрываем)
        active = c.execute('SELECT * FROM sessions WHERE user_id=? AND kind=? AND done=0', (uid, 'quotes')).fetchone()
        if active:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), active['id']))
            
        # Создаем новую сессию
        state={'round':0,'questions':questions(c)}
        sid=secrets.token_urlsafe(24)
        now = time.time()
        deadline = now + 15
        c.execute('INSERT INTO sessions (id, user_id, kind, state, deadline, done, started_at) VALUES(?,?,?,?,?,0,?)',(sid,uid,'quotes',json.dumps(state,ensure_ascii=False),deadline, now))
        
        return public_session(c.execute('SELECT * FROM sessions WHERE id=?',(sid,)).fetchone())

@app.post('/api/game/quotes/cancel')
def cancel_quotes(body: dict, authorization: str | None = Header(default=None)):
    session_id = body.get('session_id')
    with db() as c:
        uid = player(c, authorization)
        # Принудительно завершаем сессию и ставим started_at (для кулдауна)
        c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=? AND user_id=? AND done=0', (time.time(), session_id, uid))
        return {'status': 'cancelled'}

class Answer(BaseModel):
    session_id: str = Field(max_length=100)
    choice: int = Field(ge=0,le=3)
    round: int = Field(default=1,ge=1,le=3)

@app.post('/api/game/answer')
def answer(body: Answer, authorization: str | None = Header(default=None)):
    with db() as c:
        uid=player(c,authorization)
        s=c.execute('SELECT * FROM sessions WHERE id=? AND user_id=?',(body.session_id,uid)).fetchone()
        if not s or s['done']:
            raise HTTPException(409,'Попытка уже завершена. Начни новую игру.')
        state=json.loads(s['state'])
        if time.time()>s['deadline']:
            c.execute('UPDATE sessions SET done=1 WHERE id=?',(s['id'],))
            return {'status':'lost','reason':'Время вышло'}
        if body.round != state['round']+1:
            raise HTTPException(409,'Этот раунд уже обработан. Открой игру заново.')
        q=state['questions'][state['round']]
        if body.choice!=q['correct']:
            c.execute('UPDATE sessions SET done=1 WHERE id=?',(s['id'],))
            return {'status':'lost','reason':'Неверный ответ','correct':q['options'][q['correct']]}
        if state['round']==2:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?',(time.time(), s['id'],))
            return {'status':'won','card':reward(c,uid)}
        state['round']+=1
        c.execute('UPDATE sessions SET state=?,deadline=? WHERE id=?',(json.dumps(state,ensure_ascii=False),time.time()+15,s['id']))
        return {'status':'next','session':public_session(c.execute('SELECT * FROM sessions WHERE id=?',(s['id'],)).fetchone())}

# ==========================================
# ПАЗЛ
# ==========================================
class PuzzleStart(BaseModel):
    level: int = 1

@app.post('/api/game/puzzle/start')
def start_puzzle(body: PuzzleStart = None, authorization: str | None = Header(default=None)):
    if body is None: body = PuzzleStart(level=1)
    with db() as c:
        uid = player(c, authorization)
        last_p = c.execute('SELECT started_at FROM sessions WHERE user_id=? AND kind=? AND done=1 ORDER BY started_at DESC LIMIT 1', (uid, 'puzzle')).fetchone()
        if last_p and last_p['started_at'] and time.time() < last_p['started_at'] + PUZZLE_COOLDOWN:
            raise HTTPException(429, 'Пазл пока недоступен')
        
        c.execute('UPDATE sessions SET done=1, started_at=? WHERE user_id=? AND kind=? AND done=0', (time.time(), uid, 'puzzle'))
        
        # 1. Выбираем карту с учетом шансов (как в бесплатных картах)
        available_cards = c.execute('SELECT * FROM cards WHERE image != ""').fetchall()
        if not available_cards: 
            raise HTTPException(404, 'Нет карт с картинками в базе')
            
        weights = [DROP_WEIGHTS.get(card['rarity'], 1) for card in available_cards]
        card = random.choices(available_cards, weights=weights, k=1)[0]
            
        # 2. Настраиваем сетки и время под них
        pieces_map = {
            'Обычная': 3, 
            'Необычная': 3, 
            'Редкая': 3,      # 3 на 3
            'Эпическая': 4,   # 4 на 4
            'Легендарная': 5, # 5 на 5
            'Мифическая': 5   # <--- ИЗМЕНЕНО НА 5 (как у леги)
        }
        grid_size = pieces_map.get(card['rarity'], 3)
        
        img_path = BASE / card['image'].lstrip('/')
        if not img_path.exists(): raise HTTPException(404, f"Файл не найден: {card['image']}")
            
        img = Image.open(img_path).convert("RGBA")
        
        # --- ОПТИМИЗАЦИЯ ДЛЯ WEBP И СКОРОСТИ ---
        # 1. Центрируем и обрезаем до квадрата
        width, height = img.size
        min_dim = min(width, height)
        img = img.crop(((width-min_dim)/2, (height-min_dim)/2, (width+min_dim)/2, (height+min_dim)/2))
        
        # 2. Принудительно уменьшаем до 600x600 (быстро грузится и легко режется)
        img = img.resize((600, 600), Image.Resampling.LANCZOS)
        
        # 3. Режем на куски и сохраняем в WEBP (сжатие 80%)
        piece_w = 600 // grid_size
        piece_h = 600 // grid_size
        pieces_b64 = []
        for r in range(grid_size):
            for c_idx in range(grid_size):
                box = (c_idx*piece_w, r*piece_h, (c_idx+1)*piece_w, (r+1)*piece_h)
                piece = img.crop(box)
                buffered = io.BytesIO()
                # Сохраняем в WebP, качество 80 (идеальный баланс веса и качества)
                piece.save(buffered, format="WEBP", quality=80, method=6)
                # На фронтенде тоже нужно будет указать data:image/webp
                pieces_b64.append(f"data:image/webp;base64,{base64.b64encode(buffered.getvalue()).decode()}")
                
        shuffled_indices = list(range(grid_size * grid_size))
        random.shuffle(shuffled_indices)
        state = {'card_id': card['id'], 'grid_size': grid_size, 'pieces': pieces_b64}
        
        # 3. Умный таймер
        if grid_size <= 3:
            time_limit = 30
        elif grid_size == 4:
            time_limit = 60
        else:
            time_limit = 90  # 90 секунд для 5х5 (и Лега, и Мифик)

        sid = secrets.token_urlsafe(24)
        now = time.time()
        deadline = now + time_limit
        c.execute('INSERT INTO sessions (id, user_id, kind, state, deadline, done, started_at) VALUES(?,?,?,?,?,0,?)', (sid, uid, 'puzzle', json.dumps(state), deadline, now))
                  
        return {'session_id': sid, 'pieces': pieces_b64, 'shuffled_order': shuffled_indices, 'grid_size': grid_size, 'deadline': deadline, 'server_time': time.time()}

@app.post('/api/game/puzzle/finish')
def finish_puzzle(body: dict, authorization: str | None = Header(default=None)):
    session_id = body.get('session_id')
    with db() as c:
        uid = player(c, authorization)
        s = c.execute('SELECT * FROM sessions WHERE id=? AND user_id=? AND done=0', (session_id, uid)).fetchone()
        if not s: raise HTTPException(404, 'Сессия не найдена')
            
        if time.time() > s['deadline']:
            c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?',(time.time(), s['id'],))
            raise HTTPException(408, 'Время вышло')
            
        state = json.loads(s['state'])
        card_id = state['card_id']
        c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=?', (time.time(), s['id'],))
        card = c.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone()
        c.execute('INSERT INTO inventory(user_id, card_id, count) VALUES(?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (uid, card_id))
        return {'status': 'won', 'card': card_dict(card)}

@app.post('/api/game/puzzle/cancel')
def cancel_puzzle(body: dict, authorization: str | None = Header(default=None)):
    session_id = body.get('session_id')
    with db() as c:
        uid = player(c, authorization)
        c.execute('UPDATE sessions SET done=1, started_at=? WHERE id=? AND user_id=?', (time.time(), session_id, uid))
        return {'status': 'cancelled'}
    
# ==========================================
# ОБМЕНЫ (TRADES)
# ==========================================

class TradeCreate(BaseModel):
    receiver_username: str
    sender_cards: list[int]

class TradeAnswer(BaseModel):
    trade_id: int
    receiver_cards: list[int]

@app.post('/api/trades/create')
def create_trade(body: TradeCreate, authorization: str | None = Header(default=None)):
    if not body.sender_cards:
        raise HTTPException(400, 'Выберите хотя бы одну карту')
    
    # ЛИМИТ НА КОЛИЧЕСТВО КАРТ В ОДНОМ ОБМЕНЕ
    if len(body.sender_cards) > 30:
        raise HTTPException(400, 'Максимум 30 карт за один обмен')
        
    with db() as c:
        uid = player(c, authorization)
        
        search_term = body.receiver_username.strip().lstrip('@')
        receiver = c.execute('SELECT id, name FROM users WHERE LOWER(username) = LOWER(?)', (search_term,)).fetchone()
        
        if not receiver:
            raise HTTPException(404, f'Игрок с юзернеймом @{search_term} не найден.')
        if receiver['id'] == uid:
            raise HTTPException(400, 'Нельзя обмениваться с самим собой')
            
        # Проверка на активные обмены (нельзя отправить карту, которая уже в обмене)
        active_trades = c.execute('SELECT sender_cards FROM trades WHERE sender_id=? AND status IN ("pending", "waiting_confirm")', (uid,)).fetchall()
        locked = []
        for t in active_trades:
            if t['sender_cards']:
                locked.extend([int(x) for x in t['sender_cards'].split(',') if x])
        for card_id in body.sender_cards:
            if locked.count(card_id) >= c.execute('SELECT count FROM inventory WHERE user_id=? AND card_id=?', (uid, card_id)).fetchone()['count']:
                raise HTTPException(400, 'Одна из выбранных карт уже участвует в другом обмене')
                
        cards_str = ','.join(map(str, body.sender_cards))
        c.execute('''
            INSERT INTO trades (sender_id, receiver_id, sender_cards, status, created_at)
            VALUES (?, ?, ?, 'pending', ?)
        ''', (uid, receiver['id'], cards_str, time.time()))
        
        return {'status': 'ok'}

@app.get('/api/trades/incoming')
def incoming_trades(authorization: str | None = Header(default=None)):
    with db() as c:
        uid = player(c, authorization)
        rows = c.execute('''
            SELECT t.id as trade_id, u.name as sender_name, u.username as sender_username, u.photo_url as sender_photo, t.sender_cards
            FROM trades t
            JOIN users u ON t.sender_id = u.id
            WHERE t.receiver_id = ? AND t.status = 'pending'
            ORDER BY t.created_at DESC
        ''', (uid,)).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            card_ids = d['sender_cards'].split(',')
            cards_info = []
            for cid in card_ids:
                card = c.execute('SELECT * FROM cards WHERE id=?', (cid,)).fetchone()
                if card:
                    cd = card_dict(card)
                    cards_info.append(cd)
            d['cards'] = cards_info
            del d['sender_cards']
            result.append(d)
        return {'trades': result}

@app.post('/api/trades/answer')
def answer_trade(body: TradeAnswer, authorization: str | None = Header(default=None)):
    if not body.receiver_cards:
        raise HTTPException(400, 'Выберите хотя бы одну карту в ответ')
        
    with db() as c:
        uid = player(c, authorization)
        
        trade = c.execute('SELECT * FROM trades WHERE id=? AND receiver_id=? AND status="pending"', (body.trade_id, uid)).fetchone()
        if not trade:
            raise HTTPException(404, 'Обмен не найден или уже обработан')
            
        # Проверяем, что карты есть и они не в других обменах
        active_trades = c.execute('SELECT sender_cards, receiver_cards, sender_id, receiver_id FROM trades WHERE (sender_id=? OR receiver_id=?) AND status IN ("pending", "waiting_confirm") AND id!=?', (uid, uid, body.trade_id)).fetchall()
        locked = []
        for t in active_trades:
            if t['sender_id'] == uid and t['sender_cards']: locked.extend(t['sender_cards'].split(','))
            if t['receiver_id'] == uid and t['receiver_cards']: locked.extend(t['receiver_cards'].split(','))

        for card_id in body.receiver_cards:
            if str(card_id) in locked:
                raise HTTPException(400, 'Одна из выбранных карт уже участвует в другом обмене')
                
            inv = c.execute('SELECT count FROM inventory WHERE user_id=? AND card_id=?', (uid, card_id)).fetchone()
            if not inv or inv['count'] < 1:
                raise HTTPException(400, 'У вас нет одной из выбранных карт')
                
        # Сохраняем карты Игрока Б и переводим в статус ожидания
        receiver_cards_str = ','.join(map(str, body.receiver_cards))
        c.execute('UPDATE trades SET status="waiting_confirm", receiver_cards=?, updated_at=? WHERE id=?', (receiver_cards_str, time.time(), body.trade_id))
        
        return {'status': 'ok'}

class CraftRequest(BaseModel):
    card_ids: list[int]
    target_rarity: str

@app.post('/api/craft')
def craft(body: CraftRequest, authorization: str | None = Header(default=None)):
    if body.target_rarity not in CRAFT_RECIPES:
        raise HTTPException(400, 'Такого рецепта не существует')

    recipe = CRAFT_RECIPES[body.target_rarity]
    source_rarity = recipe['from']
    amount_needed = recipe['amount']

    if len(body.card_ids) != amount_needed:
        raise HTTPException(400, f'Нужно выбрать ровно {amount_needed} карт')

    with db() as c:
        uid = player(c, authorization)
        
        # Считаем, сколько копий каждой карты мы пытаемся сдать
        counts = Counter(body.card_ids)
        
        for card_id, req_count in counts.items():
            card = c.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone()
            if not card or card['rarity'] != source_rarity:
                raise HTTPException(400, 'Неверная карта для этого рецепта')
            
            inv = c.execute('SELECT count FROM inventory WHERE user_id=? AND card_id=?', (uid, card_id)).fetchone()
            
            # Проверка: у игрока должно быть достаточно карт, И ПОСЛЕ КРАФТА ДОЛЖНА ОСТАТЬСЯ ХОТЯ БЫ 1
            if not inv or inv['count'] - req_count < 1:
                raise HTTPException(400, 'Нельзя сдавать последнюю копию карты (можно только повторки)')

        # Списываем карты
        for card_id in body.card_ids:
            c.execute('UPDATE inventory SET count = count - 1 WHERE user_id=? AND card_id=?', (uid, card_id))

        # Выдаем случайную карту
        new_card = c.execute('SELECT * FROM cards WHERE rarity=? ORDER BY RANDOM() LIMIT 1', (body.target_rarity,)).fetchone()
        c.execute('INSERT INTO inventory(user_id, card_id, count) VALUES(?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (uid, new_card['id']))

        return {'status': 'ok', 'card': card_dict(new_card)}

class PromoRequest(BaseModel):
    code: str

@app.post('/api/promo')
def apply_promo(body: PromoRequest, authorization: str | None = Header(default=None)):
    with db() as c:
        uid = player(c, authorization)
        code = body.code.strip().upper()
        
        # Читаем файл промокодов
        promo_path = CONTENT_DIR / 'promos.json'
        if not promo_path.exists():
            raise HTTPException(404, 'Промокоды пока не настроены')
            
        promos = json.loads(promo_path.read_text(encoding='utf-8'))
        
        if code not in promos:
            raise HTTPException(400, 'Неверный или устаревший промокод')
            
        promo_data = promos[code]
        
        # Проверяем, не активировал ли уже этот игрок
        user_row = c.execute('SELECT promo_activated FROM users WHERE id=?', (uid,)).fetchone()
        activated = str(user_row['promo_activated'] or '').split(',')
        if code in activated:
            raise HTTPException(400, 'Вы уже активировали этот промокод')
            
        # Проверяем лимит активаций
        if promo_data.get('max_uses', 0) > 0:
            uses = c.execute('SELECT COUNT(*) FROM users WHERE promo_activated LIKE ?', (f'%{code}%',)).fetchone()[0]
            if uses >= promo_data['max_uses']:
                raise HTTPException(400, 'У этого промокода закончились активации')
                
        # Выдаем награды
        cards_to_give = []
        
        # 1. Если указано конкретное аниме, выдаем ВСЕ карты из него
        if 'anime' in promo_data:
            target_anime = promo_data['anime']
            all_cards_of_anime = c.execute('SELECT * FROM cards WHERE anime=?', (target_anime,)).fetchall()
            
            for card_row in all_cards_of_anime:
                # Выдаем по 1 штуке каждой карты из этого аниме
                c.execute('INSERT INTO inventory(user_id, card_id, count) VALUES(?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (uid, card_row['id']))
                cards_to_give.append(card_dict(card_row))
                
        # 2. Если указаны конкретные редкости (старый способ)
        elif 'cards' in promo_data:
            for reward_spec in promo_data['cards']:
                rarity = reward_spec['rarity']
                amount = reward_spec['amount']
                for _ in range(amount):
                    card_row = c.execute('SELECT * FROM cards WHERE rarity=? ORDER BY RANDOM() LIMIT 1', (rarity,)).fetchone()
                    if card_row:
                        c.execute('INSERT INTO inventory(user_id, card_id, count) VALUES(?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (uid, card_row['id']))
                        cards_to_give.append(card_dict(card_row))
                        
        # Обновляем список активированных промокодов игрока
        activated.append(code)
        c.execute('UPDATE users SET promo_activated=? WHERE id=?', (','.join(filter(None, activated)), uid))
        
        return {
            'status': 'ok', 
            'message': 'Промокод успешно активирован!', 
            'cards': cards_to_give
        }

# ==========================================
# НОВЫЕ ЭНДПОИНТЫ ДЛЯ ОБМЕНОВ (2.0)
# ==========================================

@app.post('/api/trades/confirm')
def confirm_trade(body: dict, authorization: str | None = Header(default=None)):
    """Игрок А подтверждает обмен. Тут карты наконец передаются."""
    trade_id = body.get('trade_id')
    with db() as c:
        uid = player(c, authorization)
        trade = c.execute('SELECT * FROM trades WHERE id=? AND sender_id=? AND status="waiting_confirm"', (trade_id, uid)).fetchone()
        if not trade:
            raise HTTPException(404, 'Обмен не найден или уже обработан')
            
        sender_card_ids = trade['sender_cards'].split(',')
        receiver_card_ids = trade['receiver_cards'].split(',')
        
        # Передаем карты от А к Б
        for cid in sender_card_ids:
            c.execute('UPDATE inventory SET count = count - 1 WHERE user_id=? AND card_id=?', (trade['sender_id'], cid))
            c.execute('INSERT INTO inventory (user_id, card_id, count) VALUES (?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (trade['receiver_id'], cid))
            
        # Передаем карты от Б к А
        for cid in receiver_card_ids:
            c.execute('UPDATE inventory SET count = count - 1 WHERE user_id=? AND card_id=?', (trade['receiver_id'], cid))
            c.execute('INSERT INTO inventory (user_id, card_id, count) VALUES (?, ?, 1) ON CONFLICT(user_id, card_id) DO UPDATE SET count = count + 1', (trade['sender_id'], cid))
            
        c.execute('UPDATE trades SET status="accepted", updated_at=? WHERE id=?', (time.time(), trade_id))
        return {'status': 'ok'}

@app.post('/api/trades/decline')
def decline_trade(body: dict, authorization: str | None = Header(default=None)):
    trade_id = body.get('trade_id')
    with db() as c:
        uid = player(c, authorization)
        
        trade = c.execute('SELECT * FROM trades WHERE id=?', (trade_id,)).fetchone()
        if not trade:
            return {'status': 'ok'} # Обмен уже не существует

        # Если мы ОТПРАВИТЕЛЬ, мы можем отменить его на ЛЮБОМ этапе
        if trade['sender_id'] == uid and trade['status'] in ('pending', 'waiting_confirm'):
            c.execute('UPDATE trades SET status="declined", updated_at=? WHERE id=?', (time.time(), trade_id))
            return {'status': 'ok'}

        # Если мы ПОЛУЧАТЕЛЬ, мы можем отменить его ТОЛЬКО пока он в статусе pending (мы еще не ответили)
        if trade['receiver_id'] == uid and trade['status'] == 'pending':
            c.execute('UPDATE trades SET status="declined", updated_at=? WHERE id=?', (time.time(), trade_id))
            return {'status': 'ok'}

        # Если мы получатель и статус waiting_confirm, выдается ошибка
        raise HTTPException(400, 'Вы не можете отменить этот обмен на данном этапе')

@app.get('/api/trades/active')
def get_active_trades(authorization: str | None = Header(default=None)):
    """Возвращает список активных обменов (входящие и исходящие)."""
    with db() as c:
        uid = player(c, authorization)
        
        # Ищем обмены, где мы участник и статус pending или waiting_confirm
        rows = c.execute('''
            SELECT t.*, 
                   u1.name as sender_name, u1.username as sender_username,
                   u2.name as receiver_name, u2.username as receiver_username
            FROM trades t
            JOIN users u1 ON t.sender_id = u1.id
            JOIN users u2 ON t.receiver_id = u2.id
            WHERE (t.sender_id = ? OR t.receiver_id = ?) AND t.status IN ("pending", "waiting_confirm")
            ORDER BY t.updated_at DESC, t.created_at DESC
        ''', (uid, uid)).fetchall()
        
        result = []
        for r in rows:
            d = dict(r)
            d['is_sender'] = (d['sender_id'] == uid)
            
            # Собираем инфу о картах
            d['sender_cards_info'] = []
            if d['sender_cards']:
                for cid in d['sender_cards'].split(','):
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card: d['sender_cards_info'].append(card_dict(card))
                    
            d['receiver_cards_info'] = []
            if d['receiver_cards']:
                for cid in d['receiver_cards'].split(','):
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card: d['receiver_cards_info'].append(card_dict(card))
                    
            result.append(d)
            
        return {'trades': result}

@app.get('/api/trades/history')
def get_trade_history(authorization: str | None = Header(default=None)):
    """Возвращает завершенные и отклоненные обмены."""
    with db() as c:
        uid = player(c, authorization)
        rows = c.execute('''
            SELECT t.*, 
                   u1.name as sender_name, u1.username as sender_username,
                   u2.name as receiver_name, u2.username as receiver_username
            FROM trades t
            JOIN users u1 ON t.sender_id = u1.id
            JOIN users u2 ON t.receiver_id = u2.id
            WHERE (t.sender_id = ? OR t.receiver_id = ?) AND t.status IN ("accepted", "declined")
            ORDER BY t.updated_at DESC, t.created_at DESC
            LIMIT 30
        ''', (uid, uid)).fetchall()
        
        result = []
        for r in rows:
            d = dict(r)
            d['is_sender'] = (d['sender_id'] == uid)
            
            d['sender_cards_info'] = []
            if d['sender_cards']:
                for cid in d['sender_cards'].split(','):
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card: d['sender_cards_info'].append(card_dict(card))
                    
            d['receiver_cards_info'] = []
            if d['receiver_cards']:
                for cid in d['receiver_cards'].split(','):
                    card = c.execute('SELECT * FROM cards WHERE id=?', (int(cid),)).fetchone()
                    if card: d['receiver_cards_info'].append(card_dict(card))
                    
            result.append(d)
        return {'trades': result}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)