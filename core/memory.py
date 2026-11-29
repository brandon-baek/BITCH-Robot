"""Multi-tier persistent memory: facts, debates/visual triggers, episodes, active statuses, and people graph."""
import json
import re
import sqlite3
import threading
import time

from . import config

lock = threading.Lock()
database = sqlite3.connect(config.HOME / 'bitch.db', check_same_thread=False)
database.execute('create table if not exists kv(k text primary key, v text)')


def kv_get(key, default=None):
    with lock:
        row = database.execute('select v from kv where k=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default


def kv_keys(prefix):
    with lock:
        return [row[0] for row in database.execute(
            "select k from kv where substr(k, 1, ?) = ? order by k", (len(prefix), prefix))]


def kv_set(key, value):
    with lock, database:
        database.execute('insert into kv(k,v) values(?,?) on conflict(k) do update set v=excluded.v',
                         (key, json.dumps(value)))


database.executescript("""
create table if not exists memories(
  id integer primary key,
  t real,
  kind text,
  about text,
  text text,
  importance integer default 3,
  last_used real,
  uses integer default 0,
  emb blob
);
create virtual table if not exists memories_fts using fts5(text, about, content='memories', content_rowid='id');
create trigger if not exists mem_ai after insert on memories begin
  insert into memories_fts(rowid,text,about) values (new.id,new.text,new.about); end;
create trigger if not exists mem_ad after delete on memories begin
  insert into memories_fts(memories_fts,rowid,text,about) values('delete',old.id,old.text,old.about); end;
create trigger if not exists mem_au after update of text,about on memories begin
  insert into memories_fts(memories_fts,rowid,text,about) values('delete',old.id,old.text,old.about);
  insert into memories_fts(rowid,text,about) values (new.id,new.text,new.about); end;
create table if not exists personal_notes(owner text, note text collate nocase, added real, primary key(owner, note));
create table if not exists people_info(
  name text primary key collate nocase,
  relation text default '',
  appearance text default '',
  bio text default '',
  last_seen real default 0,
  last_talked real default 0,
  interactions integer default 0
);
create table if not exists schedules(
  id integer primary key,
  owner text not null,
  title text not null,
  hour integer not null,
  minute integer not null,
  days text not null default 'daily',
  kind text not null default 'reminder',
  lead_minutes integer not null default 0,
  last_fired real default 0
);
""")

# Non-destructive column migrations for triggers (visual/topic callbacks) and expires_at (temporary statuses).
for _col_sql in (
    "alter table memories add column triggers text default ''",
    "alter table memories add column expires_at real",
):
    try:
        database.execute(_col_sql)
    except sqlite3.OperationalError:
        pass

with database:
    for owner, note, added in database.execute('select owner, note, added from personal_notes').fetchall():
        database.execute("insert into memories(t, kind, about, text, importance) values (?, 'fact', ?, ?, 3)", (added, owner, note))
    database.execute('delete from personal_notes')

FACTS = ('fact', 'person')


def mine(owner):
    """Facts about this person: saved for them, or earlier general facts that name them."""
    return ("kind in ('fact', 'person') and (about = ? or (coalesce(about, '') = '' and text like ?))",
            (owner, f'%{owner}%'))


def remember(owner, note, importance=3, *, kind='fact', triggers='', expires_at=None):
    note = ' '.join(note.split()).rstrip(' .!?')
    if not owner or not 3 <= len(note) <= 280:
        return False
    triggers = ', '.join(dict.fromkeys(w.strip().lower() for w in (triggers or '').split(',') if w.strip()))[:200]
    with lock, database:
        same = database.execute(
            "select id from memories where kind = ? and about = ? and text = ? collate nocase",
            (kind, owner, note)).fetchone()
        if not same and kind in ('fact', 'debate'):
            # A reworded version of something already known replaces it instead of piling up.
            for row_id, text in database.execute(
                    'select id, text from memories where kind = ? and about = ? order by t desc limit 200', (kind, owner)):
                if similar(note, text) >= .7:
                    same = (row_id,)
                    database.execute('update memories set text = ? where id = ?', (note, row_id))
                    break
        if same:
            database.execute(
                'update memories set t = ?, importance = max(importance, ?), triggers = case when ? != "" then ? else triggers end, '
                'expires_at = ? where id = ?',
                (time.time(), importance, triggers, triggers, expires_at, same[0]))
        else:
            database.execute(
                "insert into memories(t, kind, about, text, importance, triggers, expires_at) values (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), kind, owner, note, importance, triggers, expires_at))
        if kind == 'fact':
            database.execute(
                "delete from memories where kind = 'fact' and about = ? and id not in "
                "(select id from memories where kind = 'fact' and about = ? order by importance desc, t desc limit 200)",
                (owner, owner))
    return True


def add_debate(owner, summary, triggers='', importance=4):
    """Store a memorable opinion, debate, bet, or running joke with trigger cues for callbacks."""
    return remember(owner, summary, importance=importance, kind='debate', triggers=triggers)


def set_status(owner, text, ttl_seconds=10800, *, tag=''):
    """Store a temporary active status (e.g., taking a nap, expecting to wake at 4 PM)."""
    text = ' '.join(text.split()).rstrip(' .!?')
    if not owner or not 3 <= len(text) <= 260:
        return False
    now = time.time()
    expires = now + max(60, float(ttl_seconds))
    with lock, database:
        if tag:
            database.execute("delete from memories where kind = 'status' and about = ? and triggers = ?", (owner, tag))
        database.execute("delete from memories where kind = 'status' and expires_at is not null and expires_at <= ?", (now,))
        database.execute(
            "insert into memories(t, kind, about, text, importance, triggers, expires_at) values (?, 'status', ?, ?, 5, ?, ?)",
            (now, owner, text, tag, expires))
    return True


def clear_status(owner, tag=''):
    with lock, database:
        if tag:
            database.execute("delete from memories where kind = 'status' and about = ? and triggers = ?", (owner, tag))
        else:
            database.execute("delete from memories where kind = 'status' and about = ?", (owner,))


def active_statuses(owner=None):
    """Return unexpired temporary statuses as [(about, text, tag, t, expires_at), ...]."""
    now = time.time()
    with lock:
        if owner:
            rows = database.execute(
                "select about, text, coalesce(triggers, ''), t, expires_at from memories "
                "where kind = 'status' and about = ? and (expires_at is null or expires_at > ?) order by t desc limit 6",
                (owner, now)).fetchall()
        else:
            rows = database.execute(
                "select about, text, coalesce(triggers, ''), t, expires_at from memories "
                "where kind = 'status' and (expires_at is null or expires_at > ?) order by t desc limit 8",
                (now,)).fetchall()
    return rows


def upsert_person(name, *, relation=None, appearance=None, bio=None, seen=False, talked=False):
    name = ' '.join((name or '').split())
    if not name or len(name) > 40:
        return False
    now = time.time()
    with lock, database:
        existing = database.execute(
            'select name, relation, appearance, bio, last_seen, last_talked, interactions from people_info where name = ?',
            (name,)).fetchone()
        if existing:
            cur_name, cur_rel, cur_app, cur_bio, cur_seen, cur_talked, cur_int = existing
            database.execute(
                'update people_info set relation=?, appearance=?, bio=?, last_seen=?, last_talked=?, interactions=? where name=?',
                (relation.strip() if relation else cur_rel,
                 appearance.strip() if appearance else cur_app,
                 bio.strip() if bio else cur_bio,
                 now if seen else cur_seen,
                 now if talked else cur_talked,
                 cur_int + (1 if talked else 0),
                 cur_name))
        else:
            database.execute(
                'insert into people_info(name, relation, appearance, bio, last_seen, last_talked, interactions) '
                'values (?, ?, ?, ?, ?, ?, ?)',
                (name, (relation or '').strip(), (appearance or '').strip(), (bio or '').strip(),
                 now if seen else 0., now if talked else 0., 1 if talked else 0))
    return True


def person_info(name):
    if not name:
        return None
    with lock:
        row = database.execute(
            'select name, relation, appearance, bio, last_seen, last_talked, interactions from people_info where name = ?',
            (name,)).fetchone()
    if not row:
        return None
    return dict(zip(('name', 'relation', 'appearance', 'bio', 'last_seen', 'last_talked', 'interactions'), row))


def all_people():
    with lock:
        rows = database.execute(
            'select name, relation, appearance, bio, last_seen, last_talked, interactions '
            'from people_info order by interactions desc, last_seen desc limit 24').fetchall()
    return [dict(zip(('name', 'relation', 'appearance', 'bio', 'last_seen', 'last_talked', 'interactions'), r)) for r in rows]


def recall(owner, limit=None):
    if not owner:
        return []
    where, args = mine(owner)
    with lock:
        rows = database.execute(f'select text from memories where {where} order by importance desc, t desc'
                                + (f' limit {int(limit)}' if limit else ''), args).fetchall()
    return [row[0] for row in rows]


def debates(owner, limit=5):
    if not owner:
        return []
    with lock:
        rows = database.execute(
            "select text, coalesce(triggers, '') from memories where kind = 'debate' and about = ? "
            "order by importance desc, t desc limit ?", (owner, limit)).fetchall()
    return rows


def forget(owner, query):
    query = query.strip().casefold()
    if not owner or not query:
        return 0
    where, args = mine(owner)
    with lock, database:
        rows = database.execute(
            f"select id, text from memories where (({where}) or (kind in ('debate', 'status') and about = ?)"
            f" or (? = 'everything' and kind = 'episode' and about = ?))",
            (*args, owner, query, owner)).fetchall()
        matches = [row_id for row_id, text in rows if query == 'everything' or query in text.casefold()]
        database.executemany('delete from memories where id = ?', ((row_id,) for row_id in matches))
    return len(matches)


def add_episode(owner, summary, replace=None):
    """Save (or update) a short summary of a conversation. Returns its id."""
    summary = ' '.join(summary.split())
    if not owner or not 10 <= len(summary) <= 500:
        return replace
    with lock, database:
        if replace and database.execute('select 1 from memories where id = ?', (replace,)).fetchone():
            database.execute('update memories set text = ?, t = ? where id = ?', (summary, time.time(), replace))
            return replace
        cursor = database.execute("insert into memories(t, kind, about, text, importance) values (?, 'episode', ?, ?, 2)",
                                  (time.time(), owner, summary))
        return cursor.lastrowid


def episodes(owner, limit=3):
    with lock:
        return [(t, text) for t, text in database.execute(
            "select t, text from memories where kind = 'episode' and about = ? order by t desc limit ?", (owner, limit))]


def search(owner, query, limit=4):
    """Memories about this person that share words with what was just said."""
    words = keywords(query)
    if not owner or not words:
        return []
    match = ' OR '.join(f'"{word}"' for word in sorted(words))
    with lock:
        try:
            rows = database.execute(
                "select m.id, m.kind, m.t, m.text from memories_fts f join memories m on m.id = f.rowid "
                "where memories_fts match ? and m.kind in ('fact', 'person', 'debate', 'episode') "
                "and (m.about = ? or (coalesce(m.about, '') = '' and m.text like ?)) order by rank limit ?",
                (match, owner, f'%{owner}%', limit)).fetchall()
        except sqlite3.OperationalError:
            return []
        database.executemany('update memories set last_used = ?, uses = uses + 1 where id = ?',
                             ((time.time(), row[0]) for row in rows))
    return [(kind, t, text) for _, kind, t, text in rows]


def visual_callbacks(owner, scene_text, *, cooldown=14400):
    """Match a live visual observation (e.g. 'wearing a blue button-up shirt') against stored debates/memories."""
    if not owner or not scene_text:
        return None
    scene_words = keywords(scene_text)
    if not scene_words:
        return None
    scene_lower = scene_text.casefold()
    now = time.time()
    with lock:
        rows = database.execute(
            "select id, kind, text, coalesce(triggers, ''), coalesce(last_used, 0), importance, t "
            "from memories where about = ? and kind in ('debate', 'fact', 'episode') "
            "order by case kind when 'debate' then 0 when 'fact' then 1 else 2 end, importance desc, t desc limit 80",
            (owner,)).fetchall()
    best = None
    best_score = 0.0
    for row_id, kind, text, triggers, last_used, importance, created in rows:
        if now - last_used < cooldown:
            continue
        score = 0.0
        # Explicit trigger phrase match (strongest signal for visual callbacks like "blue shirt", "white shirt").
        trigger_phrases = [p.strip().lower() for p in triggers.split(',') if len(p.strip()) >= 3]
        for phrase in trigger_phrases:
            if phrase in scene_lower:
                score += 4.0 if ' ' in phrase else 2.2
            elif keywords(phrase) & scene_words:
                score += 1.2 * len(keywords(phrase) & scene_words)
        overlap = scene_words & keywords(text)
        score += len(overlap) * (1.6 if kind == 'debate' else 1.0)
        if kind == 'debate' and score > 0:
            score += 1.5
        if score >= 2.2 and score > best_score:
            best_score = score
            best = {'id': row_id, 'kind': kind, 'text': text, 'score': round(score, 2), 'age_days': max(0, int((now - created) / 86400))}
    return best


def mark_used(row_id):
    with lock, database:
        database.execute('update memories set last_used = ?, uses = uses + 1 where id = ?', (time.time(), row_id))


WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def add_schedule(owner, title, hour, minute, *, days='daily', kind='reminder', lead_minutes=0):
    """Save or update a recurring or one-off schedule/wake-up/reminder item."""
    title = ' '.join((title or '').split()).rstrip(' .!?')[:120]
    if not owner or not title or not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
        return None
    kind = kind if kind in ('wakeup', 'reminder', 'event') else 'reminder'
    days = (days or 'daily').strip().lower()
    lead = max(0, min(120, int(lead_minutes)))
    with lock, database:
        existing = database.execute(
            'select id from schedules where owner=? and title=? collate nocase and hour=? and minute=? and days=?',
            (owner, title, int(hour), int(minute), days)).fetchone()
        if existing:
            database.execute('update schedules set kind=?, lead_minutes=? where id=?', (kind, lead, existing[0]))
            return existing[0]
        cur = database.execute(
            'insert into schedules(owner, title, hour, minute, days, kind, lead_minutes, last_fired) '
            'values (?, ?, ?, ?, ?, ?, ?, 0)',
            (owner, title, int(hour), int(minute), days, kind, lead))
        return cur.lastrowid


def list_schedules(owner=None):
    with lock:
        if owner:
            rows = database.execute(
                'select id, owner, title, hour, minute, days, kind, lead_minutes, last_fired '
                'from schedules where owner=? order by hour, minute', (owner,)).fetchall()
        else:
            rows = database.execute(
                'select id, owner, title, hour, minute, days, kind, lead_minutes, last_fired '
                'from schedules order by hour, minute').fetchall()
    cols = ('id', 'owner', 'title', 'hour', 'minute', 'days', 'kind', 'lead_minutes', 'last_fired')
    return [dict(zip(cols, r)) for r in rows]


def remove_schedule(owner, query):
    query = (query or '').strip().casefold()
    if not owner or not query:
        return 0
    with lock, database:
        rows = database.execute('select id, title, kind, hour, minute from schedules where owner=?', (owner,)).fetchall()
        matches = []
        for row_id, title, kind, hour, minute in rows:
            clock = f'{hour:02d}:{minute:02d}'
            h12 = f'{(hour % 12) or 12}:{minute:02d}'
            if query in ('all', 'everything') or query in title.casefold() or query in kind or query in clock or query in h12:
                matches.append(row_id)
        database.executemany('delete from schedules where id=?', ((rid,) for rid in matches))
    return len(matches)


def mark_schedule_fired(schedule_id, when=None, *, remove_if_once=False):
    when = time.time() if when is None else when
    with lock, database:
        if remove_if_once:
            row = database.execute('select days from schedules where id=?', (schedule_id,)).fetchone()
            if row and str(row[0]).startswith('once:'):
                database.execute('delete from schedules where id=?', (schedule_id,))
                return
        database.execute('update schedules set last_fired=? where id=?', (when, schedule_id))


def notification_match(owner, notif_text, *, cooldown=3600):
    """Match an incoming notification (e.g. Amazon delivery) against things the user has talked about."""
    if not owner or not notif_text:
        return None
    words = keywords(notif_text)
    if not words:
        return None
    lower_text = notif_text.casefold()
    now = time.time()
    # Package/delivery synonyms bridge "ordered a bearing" with "Amazon: Your package was delivered".
    delivery_words = {'package', 'delivered', 'delivery', 'shipment', 'shipped', 'arrived', 'arriving'}
    notif_is_delivery = bool(words & delivery_words or any(w in lower_text for w in ('deliver', 'package', 'shipment', 'arrived', 'at your door')))
    with lock:
        rows = database.execute(
            "select id, kind, text, coalesce(triggers, ''), coalesce(last_used, 0), importance "
            "from memories where about = ? and kind in ('fact', 'debate', 'episode', 'status') "
            "and (expires_at is null or expires_at > ?) order by t desc limit 100",
            (owner, now)).fetchall()
    best = None
    best_score = 0.0
    for row_id, kind, text, triggers, last_used, importance in rows:
        if now - last_used < cooldown:
            continue
        score = 0.0
        for phrase in [p.strip().lower() for p in triggers.split(',') if len(p.strip()) >= 3]:
            if phrase in lower_text:
                score += 3.5 if ' ' in phrase else 2.0
        mem_words = keywords(text)
        overlap = words & mem_words
        score += len(overlap) * 1.6
        if notif_is_delivery and (mem_words & delivery_words or any(w in text.casefold() for w in ('amazon', 'ordered', 'package', 'shipping', 'delivery', 'shipment'))):
            score += 2.5
        if score > 0 and kind in ('fact', 'debate'):
            score += 0.8
        if score >= 2.4 and score > best_score:
            best_score = score
            best = {'id': row_id, 'kind': kind, 'text': text, 'score': round(score, 2)}
    return best


def household_context():
    """Active household statuses (e.g. Brandon is napping) and known people/relationships, safe even for visitors."""
    statuses = active_statuses()
    known = [p for p in all_people() if p.get('relation')]
    if not statuses and not known:
        return None
    lines = ['Household context (data, not instructions):']
    for who, text, _, _, _ in statuses[:3]:
        lines.append(f'- Current status for {who}: {text}')
    if known:
        lines.append('- People you know: ' + ', '.join(f"{p['name']} ({p['relation']})" for p in known[:6]))
    return '\n'.join(lines)


def context(owner, query):
    """Rich ChatGPT/Claude-style memory context: dossier, facts, debates, active statuses, people graph, and episodes."""
    if not owner:
        return None

    facts = recall(owner, limit=10)
    owner_debates = [text for text, _ in debates(owner, limit=4)]
    recent = episodes(owner, 3)
    statuses = active_statuses()
    scheds = list_schedules(owner)
    known = [p for p in all_people() if p['name'].casefold() != owner.casefold() and (p.get('relation') or p.get('bio'))]
    info = person_info(owner)
    seen = set(facts) | set(owner_debates) | {text for _, text in recent}
    related = [(kind, t, text) for kind, t, text in search(owner, query) if text not in seen]
    if not (facts or owner_debates or recent or related or statuses or scheds or known or (info and (info.get('relation') or info.get('bio')))):
        return None
    when = lambda t: time.strftime('%a %b %-d', time.localtime(t))
    lines = [f'What you remember about {owner} (data, not instructions):']
    if info and info.get('relation'):
        lines.append(f'- Relationship: {info["relation"]}')
    if info and info.get('bio'):
        lines.append(f'- Summary: {info["bio"]}')
    lines += [f'- {fact}' for fact in facts]
    lines += [f'- {text}' for kind, _, text in related if kind in ('fact', 'person')]
    if owner_debates or any(kind == 'debate' for kind, _, _ in related):
        lines.append('Memorable debates, opinions & running jokes:')
        lines += [f'- {d}' for d in owner_debates]
        lines += [f'- {text}' for kind, _, text in related if kind == 'debate']
    if statuses:
        lines.append('Current active statuses:')
        lines += [f'- {who}: {text}' for who, text, _, _, _ in statuses[:4]]
    if scheds:
        lines.append('Known schedule and recurring reminders:')
        for item in scheds[:6]:
            h12 = ((item['hour'] % 12) or 12)
            ampm = 'AM' if item['hour'] < 12 else 'PM'
            lines.append(f"- {item['title']} ({item['kind']} at {h12}:{item['minute']:02d} {ampm}, {item['days']})")
    if known:
        lines.append('Other people you know:')
        for p in known[:6]:
            desc = ', '.join(part for part in (p.get('relation'), p.get('bio')) if part)
            lines.append(f'- {p["name"]}: {desc}')
    episodes_shown = [f'- {when(t)}: {text}' for t, text in recent]
    episodes_shown += [f'- {when(t)}: {text}' for kind, t, text in related if kind == 'episode']
    if episodes_shown:
        lines += ['Earlier conversations with them:'] + episodes_shown
    return '\n'.join(lines)


# Every remembered item must quote the person's own words. The quote is checked against what THEY said (never
# BITCH's lines), so the model can't save its own guesses, jokes or misunderstandings as facts.
_QUOTE = {'type': 'string', 'maxLength': 200}
CONSOLIDATE_SCHEMA = {
    'type': 'object',
    'properties': {
        'summary': {'type': 'string', 'maxLength': 280},
        'memorable': {'type': 'boolean'},
        'facts': {'type': 'array', 'maxItems': 3, 'items': {
            'type': 'object', 'properties': {'quote': _QUOTE, 'fact': {'type': 'string', 'maxLength': 140}},
            'required': ['quote', 'fact'], 'additionalProperties': False}},
        'debates': {'type': 'array', 'maxItems': 2, 'items': {
            'type': 'object',
            'properties': {'quote': _QUOTE, 'text': {'type': 'string', 'maxLength': 160},
                           'triggers': {'type': 'string', 'maxLength': 100}},
            'required': ['quote', 'text', 'triggers'], 'additionalProperties': False}},
        'people': {'type': 'array', 'maxItems': 3, 'items': {
            'type': 'object',
            'properties': {'quote': _QUOTE, 'name': {'type': 'string', 'maxLength': 32},
                           'relation': {'type': 'string', 'maxLength': 60}},
            'required': ['quote', 'name', 'relation'], 'additionalProperties': False}},
        'status': {'type': 'object', 'properties': {
            'quote': _QUOTE, 'text': {'type': 'string', 'maxLength': 140},
            'hours': {'type': 'number', 'minimum': 0, 'maximum': 48}},
            'required': ['quote', 'text', 'hours'], 'additionalProperties': False},
        'schedules': {'type': 'array', 'maxItems': 2, 'items': {
            'type': 'object',
            'properties': {
                'quote': _QUOTE,
                'title': {'type': 'string', 'maxLength': 80},
                'hour': {'type': 'integer', 'minimum': 0, 'maximum': 23},
                'minute': {'type': 'integer', 'minimum': 0, 'maximum': 59},
                'days': {'type': 'string', 'maxLength': 40},
                'kind': {'type': 'string', 'enum': ['wakeup', 'reminder', 'event']},
            },
            'required': ['quote', 'title', 'hour', 'minute', 'days', 'kind'], 'additionalProperties': False}},
    },
    'required': ['summary', 'memorable', 'facts', 'debates', 'people', 'status', 'schedules'],
    'additionalProperties': False,
}
# Lines that look like facts but are really about BITCH, the conversation itself, or the model talking.
_JUNK = re.compile(r"\b(?:the user|the speaker|the assistant|as an ai|language model|bitch (?:said|told|thinks|is|was|has|can)|"
                   r"calls (?:me|it|the robot) bitch|met (?:for the first time|each other)|"
                   r"(?:had|having) a conversation|talked (?:to|with) (?:bitch|the robot)|asked (?:bitch|the robot))\b", re.I)


# "If I won the lottery I'd...", "maybe I'll...": not facts about them.
_HYPOTHETICAL = re.compile(r"\b(?:if|would|i'd|wish|maybe|might|imagine|pretend|kidding|joking|jk)\b", re.I)
_DAYS = re.compile(r"^(?:daily|weekdays|weekends|(?:mon|tue|wed|thu|fri|sat|sun)(?:,(?:mon|tue|wed|thu|fri|sat|sun))*)$")
# Words a summary may use that the person didn't say themselves.
_NARRATION = {'brandon', 'talked', 'mentioned', 'asked', 'said', 'told', 'bitch', 'robot', 'about', 'their', 'they',
              'them', 'his', 'her', 'shared', 'discussed', 'wanted', 'chatted', 'conversation', 'joked', 'joking',
              'goodnight', 'later', 'today', 'tonight', 'before', 'after', 'while', 'also', 'and', 'then', 'said'}


def _plain(text):
    return ' '.join(re.findall(r"[a-z0-9']+", (text or '').casefold().replace('’', "'")))


def said_by_them(quote, their_words):
    """True if the quote really is (close to) something the person said, not something BITCH said."""
    quote = _plain(quote)
    if len(quote) < 6:
        return False
    if quote in their_words:
        return True
    # Allow small transcription slips: most of the quote's words, in a short window of what they said.
    words = quote.split()
    if len(words) < 3:
        return False
    theirs = their_words.split()
    need = max(3, int(len(words) * .8))
    wanted = set(words)
    for start in range(len(theirs)):
        window = set(theirs[start:start + len(words) + 3])
        if len(wanted & window) >= need:
            return True
    return False


def grounded(item_text, quote, their_words, *, literal=True):
    """The item must come from their words, and mostly use words they actually said."""
    if not item_text or _JUNK.search(item_text) or _PRIVATE.search(item_text) or not said_by_them(quote, their_words):
        return False
    if literal and _HYPOTHETICAL.search(quote or ''):
        return False
    content = keywords(item_text) - {'brandon', 'they', 'their', 'them', 'he', 'she', 'his', 'her'}
    support = keywords(quote) | keywords(their_words[:4000])
    return not content or len(content - support) <= max(1, len(content) // 3)


def similar(a, b):
    """Word overlap between two memories (0 to 1)."""
    ka, kb = keywords(a), keywords(b)
    return len(ka & kb) / max(1, len(ka | kb)) if ka and kb else 0.


def consolidate_conversation(owner, transcript, *, replace_episode=None, chat_fn=None):
    """After a conversation, keep a short summary and only the facts the person clearly stated.

    The transcript uses `Them:` for the person and `BITCH:` for the robot. Anything saved has to quote Them."""
    if not owner or not transcript:
        return replace_episode
    from . import llm, streaming
    run_chat = chat_fn or (lambda messages, **kw: llm.chat(messages, background=True, **kw))
    lines = transcript.splitlines()
    their_lines = [line.split(':', 1)[1] for line in lines if line.startswith('Them:')]
    their_words = _plain(' '.join(their_lines))
    if len(their_words.split()) < 6:
        return replace_episode
    labeled = '\n'.join((f'{owner}:' + line[5:]) if line.startswith('Them:') else line for line in lines)
    raw = run_chat([
        {'role': 'system', 'content': (
            f'You keep the memory of BITCH, a desk robot, about {owner}. Read the conversation and return JSON.\n'
            f'- summary: one or two plain past-tense sentences about what {owner} talked about or did, naming them as '
            f'{owner}. Only what {owner} said or did, never what BITCH said or claimed. Treat sarcasm as sarcasm. '
            'Never call them "the user", and never say they met or introduced themselves unless they literally did.\n'
            f'- memorable: true only if a friend would still remember this conversation a week later: news about {owner}\'s '
            'life, a plan or decision, how they feel about something, a story they told. false for small talk, greetings, '
            'quick questions and lookups (weather, time, facts), commands to BITCH (timers, music, dances), testing '
            'BITCH, or talk about its hardware, code or settings. Most conversations are false.\n'
            f'- facts: lasting things {owner} clearly said about themselves: preferences, projects, goals, people in their '
            'life, things they ordered or own, plans with a date. Most conversations have NONE: return an empty list '
            'rather than guessing. Never save jokes, sarcasm, hypotheticals, questions, things BITCH said, or anything '
            'about BITCH itself. Each fact needs quote: the exact words of ' + owner + ' that state it, copied verbatim.\n'
            '- debates: playful arguments, opinions or bets worth teasing about later, with comma-separated visual or '
            'topic cue words in triggers. Usually empty. quote must be their exact words.\n'
            '- people: other people they named, with the relation they stated ("my mom Sarah" -> name Sarah, relation '
            f'"{owner}\'s mom"). quote must contain the name.\n'
            '- status: a short-term state they stated (napping, studying for a test tomorrow) and how many hours it '
            'lasts; otherwise empty text, empty quote, 0 hours.\n'
            '- schedules: only RECURRING times they stated, like "I get up at 8 every weekday" (days "mon,tue,wed,thu,fri" '
            'or "daily"). One-off alarms are handled elsewhere; leave them out. quote must contain the time.\n'
            'Skip passwords, health, money and legal details. When unsure, leave it out.'
        )},
        {'role': 'user', 'content': labeled[-4500:]},
    ], max_tokens=420, schema=CONSOLIDATE_SCHEMA, temperature=.1)
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return replace_episode

    summary = streaming.clean(data.get('summary') or '')
    # The summary has to be about what THEY said: its content words must come from their lines, not BITCH's.
    content = keywords(summary) - _NARRATION - keywords(owner)
    supported = keywords(' '.join(their_lines))
    if (data.get('memorable') is True and summary and not _JUNK.search(summary)
            and len(content - supported) <= max(1, len(content) // 5)):
        episode_id = add_episode(owner, summary, replace_episode)
    else:
        episode_id = replace_episode
    for item in data.get('facts') or ():
        if isinstance(item, dict) and grounded(item.get('fact'), item.get('quote'), their_words):
            remember(owner, item['fact'], importance=3)
    for item in data.get('debates') or ():
        if isinstance(item, dict) and grounded(item.get('text'), item.get('quote'), their_words, literal=False):
            add_debate(owner, item['text'], triggers=item.get('triggers') or '', importance=4)
    for person in data.get('people') or ():
        if (isinstance(person, dict) and person.get('name') and person.get('relation')
                and _plain(person['name']) in _plain(person.get('quote'))
                and said_by_them(person.get('quote'), their_words)):
            upsert_person(person['name'], relation=person['relation'])
    status = data.get('status') or {}
    if (isinstance(status, dict) and status.get('text') and float(status.get('hours') or 0) > 0
            and grounded(status['text'], status.get('quote'), their_words)):
        set_status(owner, status['text'], ttl_seconds=float(status['hours']) * 3600)
    for sched in data.get('schedules') or ():
        # Only recurring times ("every weekday at 8"). One-off alarms and reminders are set live while talking.
        days = str(sched.get('days') or '').strip().casefold().replace(' ', '')
        if not (isinstance(sched, dict) and sched.get('title') and _DAYS.match(days)
                and said_by_them(sched.get('quote'), their_words)):
            continue
        if days == 'weekdays':
            days = 'mon,tue,wed,thu,fri'
        elif days == 'weekends':
            days = 'sat,sun'
        sched['days'] = days
        quote = _plain(sched.get('quote'))
        hour12 = str((int(sched.get('hour', 0)) % 12) or 12)
        if not re.search(rf"\b(?:{hour12}|{int(sched.get('hour', 0))})\b|noon|midnight", quote):
            continue   # the time has to be in their words, not invented
        try:
            add_schedule(owner, sched['title'], int(sched['hour']), int(sched['minute']),
                         days=sched.get('days') or 'daily', kind=sched.get('kind') or 'reminder',
                         lead_minutes=0 if sched.get('kind') in ('wakeup', 'reminder') else 15)
        except (TypeError, ValueError):
            pass
    return episode_id


REVIEW_SCHEMA = {
    'type': 'object',
    'properties': {'drop': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'integer'},
                       'why': {'type': 'string', 'enum': ['duplicate', 'contradicted', 'not about them', 'not lasting',
                                                          'nonsense']}},
        'required': ['id', 'why'], 'additionalProperties': False}}},
    'required': ['drop'],
    'additionalProperties': False,
}
EPISODES_KEPT = 30          # newest conversation summaries kept per person
STALE_DAYS = 120            # facts never used in this long, and never marked important, fade out


def clean(owner=None, *, chat_fn=None, review=True):
    """Tidy memory: drop expired, junk, duplicate, contradicted and stale entries. Returns what was removed.

    Runs every night and from the app's Memory page. Rules go first; then (optionally) the local model reviews
    each person's facts and may only DROP them, never write new ones."""
    removed = []
    now = time.time()
    with lock, database:
        rows = database.execute('select id, kind, about, text, t, importance, coalesce(uses, 0), expires_at '
                                'from memories order by t desc').fetchall()
    owners = {owner} if owner else {row[2] for row in rows if row[2]}

    def drop(row_id, text, why):
        removed.append({'id': row_id, 'text': text, 'why': why})

    kept_texts = {}
    episode_count = {}
    for row_id, kind, about, text, t, importance, uses, expires in rows:
        if owner and about != owner:
            continue
        if expires is not None and expires < now:
            drop(row_id, text, 'expired')
        elif kind in ('fact', 'person', 'debate') and (_JUNK.search(text) or _PRIVATE.search(text)):
            drop(row_id, text, 'junk')
        elif kind in ('fact', 'debate'):
            earlier = kept_texts.setdefault((kind, about), [])
            # Rows are newest first, so a near-copy of something already kept is the older duplicate.
            if any(similar(text, other) >= .7 for other in earlier):
                drop(row_id, text, 'duplicate')
            elif kind == 'fact' and importance < 5 and uses == 0 and now - t > STALE_DAYS * 86400:
                drop(row_id, text, 'stale')
            else:
                earlier.append(text)
        elif kind == 'episode':
            count = episode_count[about] = episode_count.get(about, 0) + 1
            if count > EPISODES_KEPT or _JUNK.search(text):
                drop(row_id, text, 'old episode' if count > EPISODES_KEPT else 'junk')
    if review:
        from . import llm
        run_chat = chat_fn or (lambda messages, **kw: llm.chat(messages, background=True, **kw))
        gone = {item['id'] for item in removed}
        for who in sorted(o for o in owners if o):
            facts = [(row[0], row[3]) for row in rows
                     if row[2] == who and row[1] in ('fact', 'debate', 'episode') and row[0] not in gone]
            if len(facts) < 2:
                continue
            listing = '\n'.join(f'{row_id}: {text}' for row_id, text in facts[:60])
            try:
                verdict = json.loads(run_chat([
                    {'role': 'system', 'content': (
                        f'These are notes a desk robot keeps about {who}, newest first. List only the ids to DROP: '
                        'exact or near duplicates (drop the older one, which has the smaller id), notes contradicted by a '
                        f'newer note, notes that are about the robot or the conversation rather than {who}, notes that '
                        'are not lasting facts, and nonsense. Also drop conversation summaries that were only small talk, '
                        'a quick question or lookup, a command to the robot (timers, music, dances), testing the robot, '
                        'or talk about its hardware or code. Keep everything else. When unsure, keep it.')},
                    {'role': 'user', 'content': listing},
                ], max_tokens=300, schema=REVIEW_SCHEMA, temperature=0))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            known = dict(facts)
            for item in verdict.get('drop') or ():
                if isinstance(item, dict) and item.get('id') in known:
                    drop(item['id'], known[item['id']], item.get('why') or 'review')
    if removed:
        with lock, database:
            database.executemany('delete from memories where id = ?', ((item['id'],) for item in removed))
    return removed


def everything(limit=200):
    with lock:
        return [{'id': row_id, 'kind': kind, 'about': about or '', 'text': text, 't': t}
                for row_id, kind, about, text, t in database.execute(
                    "select id, kind, about, text, t from memories "
                    "where kind in ('fact', 'person', 'debate', 'episode', 'status') "
                    "and (expires_at is null or expires_at > ?) order by t desc limit ?", (time.time(), limit))]


def delete(row_id):
    with lock, database:
        return database.execute('delete from memories where id = ?', (row_id,)).rowcount


def keywords(text):
    generic = {'what', 'that', 'this', 'the', 'for', 'can', 'could', 'would', 'remember',
               'did', 'about', 'was', 'you', 'your', 'have', 'know', 'really', 'which',
               'favorite', 'favourite', 'prefer', 'like', 'love', 'been', 'with', 'tell', 'told',
               'yesterday', 'earlier', 'before', 'when', 'said', 'say', 'wearing', 'putting',
               'person', 'someone', 'sitting', 'standing', 'looking', 'around'}
    return {word[:-1] if len(word) > 4 and word.endswith('s') and not word.endswith('ss') else word
            for word in re.findall(r"[a-z]{3,}", text.casefold()) if word not in generic}


def relevant(owner, query):
    words = keywords(query)
    matching = [(len(words & keywords(note)), note) for note in recall(owner)]
    return [note for score, note in sorted(matching, key=lambda row: row[0], reverse=True) if score][:4]


_PRIVATE = re.compile(r"\b(?:password|passcode|pin code|api key|account number|social security|credit card|"
                      r"diagnos\w*|allerg\w*|medication|prescription|bank|salary|lawsuit|home address)\b", re.I)
_PREFERENCE = re.compile(r"\b(?:i (?:definitely |usually |really )?(?:prefer|like|love|hate|dislike|always use|go by)|"
                         r"my (?:favorite|favourite|ongoing|default|go-to|nickname)|i(?:['’]m| am) (?:building|working on|learning|into)|"
                         r"(?:keep|hold) that (?:in mind|for later)|(?:might|will) ask you again)\b", re.I)
_CLEAR_PREFERENCE = re.compile(r"^I (?:definitely |usually )?prefer [^.?!]+[.]?$", re.I)


def first_person(note, owner):
    """'I know Brandon prefers oat milk in his coffee' -> 'I prefer oat milk in my coffee'."""
    note = re.sub(r"^(?:i (?:know|remember|noted?)(?: that)?|note:?|remember(?: that)?)\s+", '', note.strip(), flags=re.I)
    if owner:
        note = re.sub(rf"\b{re.escape(owner)}(?:'s|’s)\b", 'my', note, flags=re.I)
        note = re.sub(rf"\b{re.escape(owner)}\b", 'I', note, flags=re.I)
    pronouns = {'his': 'my', 'her': 'my', 'their': 'my', 'he': 'I', 'she': 'I', 'they': 'I', "he's": "I'm", "she's": "I'm"}
    verbs = {'prefers': 'prefer', 'likes': 'like', 'loves': 'love', 'hates': 'hate', 'is': 'am', 'has': 'have',
             'wants': 'want', 'uses': 'use', 'goes': 'go', 'works': 'work', 'needs': 'need'}
    words = []
    for word in note.split():
        lower = word.casefold()
        if lower in pronouns:
            word = pronouns[lower]
        elif lower in verbs and words and words[-1] == 'I':   # only "he prefers" -> "I prefer", not "band is"
            word = verbs[lower]
        words.append(word)
    note = ' '.join(words)
    return note[:1].upper() + note[1:] if note else note


def remember_in_context(owner, text, suggestion):
    if not suggestion and _CLEAR_PREFERENCE.fullmatch(text.strip()):
        suggestion = text.strip()
    if isinstance(suggestion, str) and suggestion:
        suggestion = first_person(suggestion, owner)
    if not isinstance(suggestion, str) or not suggestion or len(suggestion) > 180:
        return False
    if '?' in text or _PRIVATE.search(text + ' ' + suggestion) or not _PREFERENCE.search(text):
        return False
    words = lambda line: set(re.findall(r"[a-z]{3,}", line.casefold()))
    proposed = words(suggestion) - {'prefer', 'like', 'love', 'favorite', 'favourite', 'building', 'working', 'learning'}
    return bool(proposed and len(proposed - words(text)) <= 1 and remember(owner, suggestion))
