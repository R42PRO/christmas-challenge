from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path
import os, json, time, secrets, threading, re
import qrcode
from qrcode.image.svg import SvgPathImage
from questions import QUESTIONS, FACTS
ROOT=Path(__file__).resolve().parent
ROOMS={}; LOCK=threading.RLock(); ALPHABET='ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
REVEAL=6; RANK=5; TTL=8*3600

def now(): return time.time()
def token(): return secrets.token_urlsafe(24)
def player(name): return {'name':name,'answers':{}}
def start_question(r,i,t): r.update(phase='question',index=i,deadline=t+r['duration'],started=t,round=token())
def advance(r,t=None):
 t=now() if t is None else t
 if r['phase']=='question' and t>=r['deadline']: r.update(phase='reveal',deadline=0)
def ranks(r,pid):
 rows=[]
 for k,p in r['players'].items():
  a=[v for i,v in p['answers'].items() if r['phase'] not in ('question','paused') or i!=r['index']]
  rows.append({'name':p['name'],'score':sum(v['points'] for v in a),'correct':sum(v['points']>0 for v in a),'me':k==pid,'elapsed':sum(v['elapsed'] for v in a if v['points']>0),'avg_time':round(sum(v['elapsed'] for v in a)/len(a),2) if a else None})
 rows.sort(key=lambda v:(-v['score'],-v['correct'],v['elapsed'],v['name'].casefold()))
 for i,v in enumerate(rows): v['rank']=i+1; del v['elapsed']
 return rows

def state(r,pid):
 advance(r); p=r['players'].get(pid); ph=r['phase']; i=r['index']; rows=ranks(r,pid); me=next((v for v in rows if v['me']),None)
 out={'code':r['code'],'phase':ph,'index':i,'total':len(QUESTIONS),'duration':r['duration'],'remaining':r.get('paused_left',0) if ph=='paused' else max(0,r['deadline']-now()),'round':r.get('round',''),'count':len(r['players']),'answered':sum(i in v['answers'] for v in r['players'].values()),'joined':bool(p),'host':pid==r['host'],'leaderboard':rows if ph not in ('question','paused') else [],'me':me}
 if ph=='lobby': out['names']=[v['name'] for v in r['players'].values()]
 if out['host'] and ph in ('question','paused'): out['statuses']=[{'name':v['name'],'answered':i in v['answers'],'time':round(v['answers'][i]['elapsed'],2) if i in v['answers'] else None} for v in r['players'].values()]
 if ph in ('question','paused','reveal'):
  q,opts,c,n=QUESTIONS[i]; a=p['answers'].get(i,{}) if p else {}; out.update(question=q,options=opts,selected=a.get('choice'),response_time=round(a['elapsed'],2) if 'elapsed' in a else None)
  if ph=='reveal':
   out.update(correct=c,note=n,earned=a.get('points',0),distribution=[sum(v['answers'].get(i,{}).get('choice')==j for v in r['players'].values()) for j in range(4)])
   speed=[]
   for k,v in r['players'].items():
    ans=v['answers'].get(i)
    speed.append({'name':v['name'],'me':k==pid,'time':ans['elapsed'] if ans else None,'correct':ans['choice']==c if ans else False})
   speed.sort(key=lambda x:(x['time'] is None,x['time'] if x['time'] is not None else 0,x['name'].casefold()))
   for x in speed:
    if x['time'] is not None: x['time']=round(x['time'],2)
   out['speed']=speed
 if ph=='finished' and p:
  out['facts']=FACTS; out['review']=[{'question':q,'options':o,'correct':c,'note':n,'selected':p['answers'].get(j,{}).get('choice'),'points':p['answers'].get(j,{}).get('points',0),'time':round(p['answers'][j]['elapsed'],2) if j in p['answers'] else None} for j,(q,o,c,n) in enumerate(QUESTIONS)]
 return out
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def send(self,status,data,ctype='application/json; charset=utf-8'):
  if isinstance(data,dict): data=json.dumps(data,ensure_ascii=False).encode()
  self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.end_headers()
  try: self.wfile.write(data)
  except (BrokenPipeError,ConnectionResetError): pass
 def err(self,msg,status=400): return self.send(status,{'error':msg})
 def origin(self):
  if os.getenv('PUBLIC_URL'): return os.environ['PUBLIC_URL'].rstrip('/')
  if os.getenv('RENDER_EXTERNAL_URL'): return os.environ['RENDER_EXTERNAL_URL'].rstrip('/')
  host=self.headers.get('Host','localhost'); scheme='https' if self.headers.get('X-Forwarded-Proto')=='https' else 'http'
  return scheme+'://'+host
 def do_GET(self):
  u=urlparse(self.path); code=parse_qs(u.query).get('room',[''])[0].upper(); pid=self.headers.get('X-Player','')
  if u.path=='/': return self.send(200,(ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
  if u.path=='/health': return self.send(200,{'ok':True})
  if u.path=='/qr.svg':
   with LOCK:
    if code not in ROOMS: return self.err('Room not found.',404)
   return self.send(200,qrcode.make(self.origin()+'/?room='+code,image_factory=SvgPathImage).to_string(),'image/svg+xml')
  if u.path=='/api/state':
   with LOCK:
    r=ROOMS.get(code)
    if not r: return self.err('Room expired or not found.',404)
    return self.send(200,state(r,pid))
  return self.err('Not found',404)
 def do_POST(self):
  try:
   n=int(self.headers.get('Content-Length','0')); assert 0<n<=4096; d=json.loads(self.rfile.read(n)); assert isinstance(d,dict)
  except Exception: return self.err('Invalid request')
  path=urlparse(self.path).path; code=str(d.get('room','')).upper(); pid=self.headers.get('X-Player',''); t=now()
  with LOCK:
   for k in list(ROOMS):
    if t-ROOMS[k]['created']>TTL: del ROOMS[k]
   if path in ('/api/create','/api/join'):
    name=' '.join(str(d.get('name','')).split())
    if not 1<=len(name)<=24: return self.err('Enter a name of 1–24 characters.')
    if path=='/api/create':
     if len(ROOMS)>=100: return self.err('Too many active rooms. Try again later.',503)
     while True:
      code=''.join(secrets.choice(ALPHABET) for _ in range(6))
      if code not in ROOMS: break
     pid=token(); ROOMS[code]={'code':code,'host':pid,'players':{pid:player(name)},'phase':'lobby','index':-1,'duration':20,'deadline':0,'created':t}
     return self.send(200,{'room':code,'player':pid})
    r=ROOMS.get(code)
    if not r: return self.err('Room not found. Check the code.',404)
    if r['phase']!='lobby': return self.err('This game has already started.')
    if len(r['players'])>=60: return self.err('Room is full (60 players).')
    if any(v['name'].casefold()==name.casefold() for v in r['players'].values()): return self.err('Name already taken. Choose another.')
    pid=token(); r['players'][pid]=player(name); return self.send(200,{'room':code,'player':pid})
   r=ROOMS.get(code)
   if not r: return self.err('Room expired or not found.',404)
   advance(r,t); p=r['players'].get(pid)
   if not p: return self.err('Join the room first.',403)
   if path=='/api/start':
    if pid!=r['host']: return self.err('Only the host can start.',403)
    if r['phase']!='lobby': return self.err('Game already started.')
    if len(r['players'])<2: return self.err('At least two players are needed.')
    dur=d.get('duration',20)
    if type(dur)!=int or dur not in (10,15,20,30,45,60): return self.err('Invalid timer.')
    r['duration']=dur; start_question(r,0,t); return self.send(200,state(r,pid))
   if path in ('/api/next','/api/pause','/api/resume','/api/reveal','/api/stop','/api/restart'):
    if pid!=r['host']: return self.err('Only the host can control the game.',403)
    ph=r['phase']
    if d.get('round','')!=r.get('round',''): return self.err('Round changed. Try again.')
    if path=='/api/next':
     if ph!='reveal': return self.err('Wait for the current answer reveal.')
     if r['index']==len(QUESTIONS)-1: r.update(phase='finished',deadline=0)
     else: start_question(r,r['index']+1,t)
    elif path=='/api/pause':
     if ph!='question': return self.err('No active question to pause.')
     r.update(phase='paused',paused_left=max(0,r['deadline']-t),deadline=0)
    elif path=='/api/resume':
     if ph!='paused': return self.err('Game is not paused.')
     left=r['paused_left']; r.update(phase='question',deadline=t+left,started=t-(r['duration']-left))
    elif path=='/api/reveal':
     if ph not in ('question','paused'): return self.err('No active question.')
     r.update(phase='reveal',deadline=0)
    elif path=='/api/stop':
     if ph not in ('question','paused','reveal'): return self.err('No active game to stop.')
     r.update(phase='stopped',deadline=0)
    else:
     for v in r['players'].values(): v['answers'].clear()
     r.update(phase='lobby',index=-1,deadline=0,round='',paused_left=0,created=t)
    return self.send(200,state(r,pid))
   if path=='/api/answer':
    i=r['index']; c=d.get('choice')
    if r['phase']!='question' or d.get('index')!=i or d.get('round')!=r.get('round'): return self.err('Question closed.')
    if i in p['answers']: return self.err('Answer already submitted.')
    if type(c)!=int or not 0<=c<4: return self.err('Invalid answer.')
    elapsed=max(0,min(r['duration'],t-r['started'])); points=500+round(500*max(0,min(1,(r['deadline']-t)/r['duration']))) if c==QUESTIONS[i][2] else 0
    p['answers'][i]={'choice':c,'points':points,'elapsed':elapsed}
    if all(i in v['answers'] for v in r['players'].values()): r.update(phase='reveal',deadline=0)
    return self.send(200,state(r,pid))
   return self.err('Not found',404)
if __name__=='__main__':
 port=int(os.getenv('PORT','8765')); print(f'Christmas Challenge on port {port}',flush=True); ThreadingHTTPServer(('0.0.0.0',port),Handler).serve_forever()
