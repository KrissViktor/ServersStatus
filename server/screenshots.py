"""Short-lived, explicitly requested screenshots from interactive server sessions."""
import base64
import hmac
import json
import os
import secrets
import time
from urllib.parse import parse_qs, quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

SCHEMA = """
CREATE TABLE IF NOT EXISTS screenshot_hosts(agent TEXT PRIMARY KEY, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS screenshot_jobs(
    id TEXT PRIMARY KEY, agent TEXT NOT NULL, recipient TEXT NOT NULL,
    expires REAL NOT NULL, state TEXT NOT NULL, next_photo INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS screenshot_images(
    job TEXT NOT NULL, screen INTEGER NOT NULL, jpeg BLOB NOT NULL, PRIMARY KEY(job,screen));
"""
MAX_UPLOAD = 12 * 1024**2
MAX_IMAGE = 512 * 1024
MAX_SCREENS = 16
PRIVATE = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}


def cleanup(c, now):
    c.execute('DELETE FROM screenshot_images WHERE job IN (SELECT id FROM screenshot_jobs WHERE expires<=?)',(now,))
    c.execute('DELETE FROM screenshot_jobs WHERE expires<=?',(now,))


def available(c, now):
    return c.execute('''SELECT a.id, COALESCE(p.display_name,a.id) AS name FROM screenshot_hosts h
        JOIN agents a ON a.id=h.agent LEFT JOIN agent_profiles p ON a.id=p.agent
        WHERE h.seen>? ORDER BY name,a.id''',(now-45,)).fetchall()


def enqueue(c, agent, recipient, now):
    cleanup(c,now)
    if not any(row['id']==agent for row in available(c,now)):
        return None
    existing=c.execute("SELECT id FROM screenshot_jobs WHERE agent=? AND recipient=? AND state IN ('queued','running')",
                       (agent,recipient)).fetchone()
    if existing:
        return existing['id']
    if c.execute('SELECT COUNT(*) FROM screenshot_jobs').fetchone()[0]>=20:
        return None
    identifier=secrets.token_hex(16)
    c.execute("INSERT INTO screenshot_jobs(id,agent,recipient,expires,state) VALUES (?,?,?,?,'queued')",
              (identifier,agent,recipient,now+300))
    from .events import record
    record(c,agent,'security','Запрошен снимок экрана сервера')
    return identifier


def telegram_owner(sender):
    from .bot_portal import admins
    owner=os.environ.get('STATUS_SCREENSHOT_TELEGRAM_ADMIN_ID','').strip()
    return bool(owner and sender==owner and sender in admins())


def deliver(db, token):
    """Deliver one image per polling cycle, only to the configured superadmin."""
    owner=os.environ.get('STATUS_SCREENSHOT_TELEGRAM_ADMIN_ID','').strip()
    if not telegram_owner(owner):
        return
    import httpx
    with db() as c:
        job=c.execute("""SELECT j.id,j.agent,j.recipient,j.next_photo,i.jpeg FROM screenshot_jobs j
            LEFT JOIN screenshot_images i ON i.job=j.id AND i.screen=j.next_photo
            WHERE j.recipient=? AND j.expires>? AND (j.state='failed' OR (j.state='ready' AND i.jpeg IS NOT NULL))
            ORDER BY j.expires LIMIT 1""",(owner,time.time())).fetchone()
    if not job or not telegram_owner(job['recipient']):
        return
    if job['jpeg'] is None:
        from .notifications import telegram_request
        from .notification_types import DeliveryError
        try:
            telegram_request(token,'sendMessage',{'chat_id':owner,'text':'Не удалось сделать снимок. / Screenshot capture failed.'})
        except DeliveryError:
            return
        with db() as c:
            c.execute("UPDATE screenshot_jobs SET state='delivered' WHERE id=? AND state='failed'",(job['id'],))
        return
    try:
        with httpx.Client(proxy=os.environ.get('STATUS_TELEGRAM_PROXY') or None,timeout=12,trust_env=False) as client:
            response=client.post('https://api.telegram.org/bot'+token+'/sendPhoto',
                data={'chat_id':job['recipient'],'protect_content':'true','caption':f'{job["agent"]} · {job["next_photo"]+1}'},
                files={'photo':('screen.jpg',job['jpeg'],'image/jpeg')})
            if not response.is_success or not response.json().get('ok'):
                return
    except (httpx.HTTPError,ValueError):
        return
    with db() as c:
        c.execute('UPDATE screenshot_jobs SET next_photo=next_photo+1 WHERE id=? AND next_photo=?',
                  (job['id'],job['next_photo']))


def register(app, db, report_token, csrf_token):
    from .access import principal
    from .console import read_body
    from .dashboard import esc, page

    def authorize(request):
        user=principal(request,db)
        if not user or user['role']!='superadmin':
            raise HTTPException(403)

    @app.post('/screenshots/{agent}')
    async def request_image(agent: str, request: Request):
        authorize(request)
        fields=parse_qs((await read_body(request,4096)).decode('utf-8','replace'))
        if not hmac.compare_digest(fields.get('csrf',[''])[0].encode(),csrf_token(request).encode()):
            raise HTTPException(403)
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            identifier=enqueue(c,agent,'',time.time())
        if identifier is None:
            return HTMLResponse(page('<p>Нет доступного сеанса для создания снимка. Повторите позже.</p>'),409,PRIVATE)
        return RedirectResponse('/screenshots/view/'+identifier,303,headers=PRIVATE)

    @app.get('/screenshots/view/{identifier}')
    def view(identifier: str, request: Request):
        authorize(request)
        with db() as c:
            job=c.execute("SELECT * FROM screenshot_jobs WHERE id=? AND expires>? AND recipient=''",(identifier,time.time())).fetchone()
            if not job:
                raise HTTPException(404)
            images=c.execute('SELECT screen FROM screenshot_images WHERE job=? ORDER BY screen',(identifier,)).fetchall()
        content='<h1>Снимки экрана</h1><a href="/servers/'+quote(job['agent'],safe='')+'">← Обзор</a>'
        headers=dict(PRIVATE)
        if job['state'] in ('queued','running'):
            headers['Refresh']='3'
            content+='<p>Ожидаем снимки с сервера…</p>'
        elif job['state']=='failed':
            content+='<p>Сеанс сервера не смог сделать снимок.</p>'
        for image in images:
            screen=image['screen']
            content+=f'<figure><figcaption><span>Экран</span> {screen+1}</figcaption><img style="max-width:100%" src="/screenshots/view/{esc(identifier)}/{screen}" alt=""></figure>'
        return HTMLResponse(page(content),headers=headers)

    @app.get('/screenshots/view/{identifier}/{screen}')
    def image(identifier: str, screen: int, request: Request):
        authorize(request)
        with db() as c:
            row=c.execute('''SELECT i.jpeg FROM screenshot_images i JOIN screenshot_jobs j ON j.id=i.job
                             WHERE i.job=? AND i.screen=? AND j.expires>? AND j.recipient='' ''',
                          (identifier,screen,time.time())).fetchone()
        if not row:
            raise HTTPException(404)
        return Response(row['jpeg'],media_type='image/jpeg',headers=PRIVATE)

    @app.post('/api/screenshots/{agent}/claim')
    def claim(agent: str, request: Request):
        report_token(agent,request.headers.get('authorization',''))
        now=time.time()
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            cleanup(c,now)
            c.execute('INSERT INTO screenshot_hosts VALUES (?,?) ON CONFLICT(agent) DO UPDATE SET seen=excluded.seen',(agent,now))
            row=c.execute("SELECT id FROM screenshot_jobs WHERE agent=? AND state='queued' ORDER BY expires LIMIT 1",(agent,)).fetchone()
            if row:
                c.execute("UPDATE screenshot_jobs SET state='running' WHERE id=?",(row['id'],))
        return JSONResponse({'job':row['id'] if row else None},headers=PRIVATE)

    @app.post('/api/screenshots/{agent}/{identifier}/result')
    async def result(agent: str, identifier: str, request: Request):
        report_token(agent,request.headers.get('authorization',''))
        try:
            encoded=json.loads(await read_body(request,MAX_UPLOAD))
            if not isinstance(encoded,list) or len(encoded)>MAX_SCREENS:
                raise ValueError
            images=[base64.b64decode(value,validate=True) for value in encoded]
            if any(not (4<=len(jpeg)<=MAX_IMAGE and jpeg.startswith(b'\xff\xd8') and jpeg.endswith(b'\xff\xd9')) for jpeg in images):
                raise ValueError
        except (ValueError,TypeError):
            raise HTTPException(400) from None
        with db() as c:
            changed=c.execute("""UPDATE screenshot_jobs SET state=? WHERE id=? AND agent=?
                                 AND state='running' AND expires>?""",
                              ('ready' if images else 'failed',identifier,agent,time.time())).rowcount
            if not changed:
                raise HTTPException(404)
            c.executemany('INSERT INTO screenshot_images VALUES (?,?,?)',
                          [(identifier,index,jpeg) for index,jpeg in enumerate(images)])
        return Response(status_code=204)
