#!/usr/bin/env python3
import json, os, re, time, threading, urllib.error, urllib.request, urllib.parse, subprocess, socket, ipaddress, sys, uuid, hmac, secrets, hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import oc_net

ROOT=Path(__file__).resolve().parent.parent
PLUGIN_ID='opencreator_power_manager'
VERSION='1.4.4'
PORT=int(os.environ.get('OC_PM_PORT') or 8890)
OC=Path(os.environ.get('OC_ROOT') or '/usr/data/opencreator')
DATA=Path(os.environ.get('OC_PM_DATA') or OC/'opencreator_power_manager_data')
CFG_DIR=Path(os.environ.get('OC_CONFIG_DIR') or OC/'klipper'/'config')
TUNNELED_SCRIPT=Path(os.environ.get('OC_TUNNELED_SCRIPT') or OC/'tunneled'/'tunneled.sh')
API_CONFIG=Path(os.environ.get('OC_API_CONFIG') or OC/'api-server.json')
NAME_RE=re.compile(r'^[A-Za-z0-9_]{1,48}$')
MASK='********'
SECRET_KEYS=('token','password','meter_token','api_key')
MAX_BODY=256*1024
DATA.mkdir(parents=True, exist_ok=True)
CFG=DATA/'config.json'
STATE=DATA/'state.json'
DEFAULT_DEVICE={'id':'printer_plug','enabled':False,'name':'printer_plug','label':'Printer Power','device_type':'tasmota','params':{},'automation_mode':'manual','startup_action':'none','print_start_action':'none','print_finished_action':'none','print_start_hotend_threshold':0,'print_start_bed_threshold':0,'print_finished_hotend_threshold':0,'print_finished_bed_threshold':0,'print_finished_delay_seconds':60,'protect_off':True,'hotend_threshold':50,'bed_threshold':45,'use_bed':False,'delay_seconds':60,'energy_enabled':False,'price_kwh':0.30,'currency':'EUR'}
DEFAULT={'devices':[dict(DEFAULT_DEVICE)]}
LOCK=threading.RLock(); STOP=threading.Event()
ALLOWED_OFF=('idle','complete','cancelled','standby','error')
HOTEND_RE=re.compile(r'^extruder(?:[0-9]+)?$')
MODES=('manual','on_print_start','off_after_print','on_print_start_off_after_print')

def load(path, default):
    try: return json.loads(path.read_text())
    except Exception: return json.loads(json.dumps(default))

def save(path,obj):
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(obj,indent=2)); tmp.chmod(0o600); tmp.replace(path)

def normalize_device(d, index=0):
    source=dict(d or {})
    x=dict(DEFAULT_DEVICE); x.update(source)
    x.pop('moonraker_url',None)
    x.pop('sbc_sync',None)
    x.pop('fan_off',None)
    x['params']=dict(x.get('params') or {})
    x['id']=str(x.get('id') or x.get('name') or ('device_'+str(index+1)))
    x['name']=str(x.get('name') or x['id'])
    if 'automation_mode' not in source:
        x['automation_mode']='off_after_print' if source.get('auto_off',False) else 'manual'
    x.pop('auto_off',None)
    if x['automation_mode'] not in MODES: x['automation_mode']='manual'
    legacy=x['automation_mode']
    if 'startup_action' not in source: x['startup_action']='none'
    if 'print_start_action' not in source:
        x['print_start_action']='on' if legacy in ('on_print_start','on_print_start_off_after_print') else 'none'
    if 'print_finished_action' not in source:
        x['print_finished_action']='off' if legacy in ('off_after_print','on_print_start_off_after_print') else 'none'
    for key in ('startup_action','print_start_action','print_finished_action'):
        if x.get(key) not in ('none','on','off'): x[key]='none'
    x['print_start_hotend_threshold']=max(0,float(x.get('print_start_hotend_threshold',0)))
    x['print_start_bed_threshold']=max(0,float(x.get('print_start_bed_threshold',0)))
    x['print_finished_hotend_threshold']=max(0,float(x.get('print_finished_hotend_threshold',0)))
    x['print_finished_bed_threshold']=max(0,float(x.get('print_finished_bed_threshold',0)))
    x['print_finished_delay_seconds']=max(0,int(x.get('print_finished_delay_seconds',60)))
    x['hotend_threshold']=float(x.get('hotend_threshold',50))
    x['bed_threshold']=float(x.get('bed_threshold',45))
    x['delay_seconds']=max(0,int(x.get('delay_seconds',60)))
    x['price_kwh']=float(x.get('price_kwh',0.30))
    x['use_bed']=bool(x.get('use_bed',False))
    x['protect_off']=bool(x.get('protect_off',True))
    x['enabled']=bool(x.get('enabled',False)); x['energy_enabled']=bool(x.get('energy_enabled',False))
    return x

def cfg():
    with LOCK: raw=load(CFG,DEFAULT)
    if isinstance(raw,dict) and isinstance(raw.get('devices'),list):
        c={'devices':[normalize_device(d,i) for i,d in enumerate(raw['devices'])], 'hotend_objects':list(raw.get('hotend_objects') or []), 'hotend_discovered_at':raw.get('hotend_discovered_at')}
    elif isinstance(raw,dict):
        # Migrate the former single-device config without dropping any device settings.
        d=normalize_device(raw,0)
        c={'devices':[d], 'hotend_objects':list(raw.get('hotend_objects') or [])}
    else: c=json.loads(json.dumps(DEFAULT))
    for d in c['devices']: d['hotend_objects']=list(c.get('hotend_objects') or [])
    return c

_RES={}
def resolve_ip(host):
    """IP address for a name/address (Avahi for .local: the Creator libc cannot), cached 60 s."""
    host=str(host or '').strip()
    try: return ipaddress.ip_address(host)
    except ValueError: pass
    now=time.time(); hit=_RES.get(host)
    if hit and now<hit[1]: return hit[0]
    ip=oc_net.known(host); ip=ipaddress.ip_address(ip) if ip else None
    if ip is None and host.endswith('.local'):
        try:
            r=subprocess.run(['/opt/bin/avahi-resolve-host-name','-4',host],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,universal_newlines=True,timeout=4)
            for field in reversed(r.stdout.split()):
                try: ip=ipaddress.ip_address(field); break
                except ValueError: pass
        except Exception: pass
    if ip is None:
        try: ip=ipaddress.ip_address(socket.gethostbyname(host))
        except Exception: ip=None
    _RES[host]=(ip,now+(60 if ip else 5))
    return ip

def lan_ip(url, strict=True):
    """Only LAN / loopback targets are allowed: the page must not turn the Creator into a web proxy."""
    parts=urllib.parse.urlsplit(url)
    if parts.scheme not in ('http','https') or not parts.hostname: raise RuntimeError('Invalid URL: '+str(url)[:80])
    ip=resolve_ip(parts.hostname)
    if ip is None:
        if strict: raise RuntimeError('Cannot resolve '+parts.hostname)
        return None
    if not (ip.is_private or ip.is_loopback or ip.is_link_local):
        raise RuntimeError('Only LAN addresses are allowed: '+parts.hostname)
    return ip

def req(url, method='GET', data=None, headers=None, timeout=5, allow=()):
    parts=urllib.parse.urlsplit(url); h={}
    ip=None if parts.hostname in allow else lan_ip(url)
    if ip is not None and ip.version==4 and parts.hostname!=str(ip):   # connect by IP, keep the original Host header
        port=':'+str(parts.port) if parts.port else ''
        h['Host']=parts.netloc.rsplit('@',1)[-1]
        url=urllib.parse.urlunsplit((parts.scheme,str(ip)+port,parts.path,parts.query,''))
    if data is None: body=None
    elif isinstance(data,(bytes,bytearray)): body=bytes(data)
    else: body=json.dumps(data).encode()
    if body is not None: h['Content-Type']='application/json'
    h.update(headers or {})
    r=urllib.request.Request(url,data=body,headers=h,method=method)
    with urllib.request.urlopen(r,timeout=timeout) as x: return x.read()

def remote_host():
    try: host=str(json.loads(API_CONFIG.read_text()).get('remote_host') or '').strip()
    except Exception: host=''
    return oc_net.linked() or host or 'opencreatorsbc.local'

def current_mode():
    """Tunneled when tunneled.sh is executable (as the other OpenCreator plugins decide)."""
    try: return 'tunneled' if TUNNELED_SCRIPT.stat().st_mode & 0o111 else 'soc'
    except OSError: return 'soc'

def resolve_sbc_ip():
    ip=resolve_ip(remote_host())
    return str(ip) if ip is not None and ip.version==4 and not ip.is_loopback else None

def moonraker_base():
    if os.environ.get('OC_MOONRAKER_URL'): return os.environ['OC_MOONRAKER_URL'].rstrip('/')   # tests / manual override
    if current_mode()=='soc': return 'http://127.0.0.1:7125'
    ip=resolve_sbc_ip()
    if not ip: raise RuntimeError('Tunneled mode: cannot resolve '+remote_host())
    return 'http://'+ip+':7125'

def mr(c, endpoint, payload=None):
    url = moonraker_base().rstrip('/') + endpoint
    raw = req(url, 'POST' if payload is not None else 'GET', payload)
    return json.loads(raw.decode() or '{}')

def discover_hotends(c, persist=True):
    """Ask Moonraker which extruder heater objects really exist; save their names."""
    data=mr(c,'/printer/objects/list').get('result',{}).get('objects',[])
    names=sorted((n for n in data if HOTEND_RE.fullmatch(str(n))), key=lambda n:(0 if n=='extruder' else int(n[len('extruder'):] or 0)))
    if not names:
        raise RuntimeError('Moonraker reports no extruder heater objects')
    if persist:
        with LOCK:
            raw=load(CFG,DEFAULT)
            if not isinstance(raw,dict): raw={}
            raw['hotend_objects']=names
            raw['hotend_discovered_at']=int(time.time())
            save(CFG,raw)
    return names

def printer_status(c):
    try:
        names=list(c.get('hotend_objects') or [])
        if not names:
            names=discover_hotends(c,True)
        query='?print_stats&heater_bed&'+'&'.join(urllib.parse.quote(n,safe='') for n in names)
        d=mr(c,'/printer/objects/query'+query)
        st=d.get('result',{}).get('status',{})
        hotends=[]
        for name in names:
            obj=st.get(name)
            hotends.append({'name':name,'temperature':obj.get('temperature') if obj else None,'target':obj.get('target') if obj else None,'available':bool(obj)})
        first=hotends[0] if hotends else {}
        return {'ok':True,'print':st.get('print_stats',{}).get('state','unknown'),'hotends':hotends,
                'hotend_count':len(names),'hotend_objects':names,
                'hotend':first.get('temperature'),'hotend_target':first.get('target'),
                'bed':st.get('heater_bed',{}).get('temperature'),'bed_target':st.get('heater_bed',{}).get('target')}
    except Exception as e: return {'ok':False,'error':str(e),'print':'unknown','hotends':[],'hotend_count':0}

def status(c): return printer_status(c)

def event_temperature_met(s, hot_threshold, bed_threshold, use_bed, heating):
    compare = (lambda value, limit: float(value) >= float(limit)) if heating else (lambda value, limit: float(value) <= float(limit))
    if float(hot_threshold) > 0:
        hs = s.get('hotends') or []
        if not hs or not all(h.get('available') and h.get('temperature') is not None and compare(h['temperature'], hot_threshold) for h in hs):
            return False
    if use_bed and float(bed_threshold) > 0:
        if s.get('bed') is None or not compare(s['bed'], bed_threshold):
            return False
    return True

def all_hotends_cool(s, threshold):
    hs=s.get('hotends') or []
    return len(hs)>0 and all(h.get('available') and h.get('temperature') is not None and float(h['temperature'])<=float(threshold) and float(h.get('target') or 0)==0 for h in hs)

def addr(p):
    a=str(p.get('address') or '').strip().rstrip('/')
    return a if (not a or a.startswith(('http://','https://'))) else 'http://'+a

def tasmota_auth(url,p,typ):
    if typ=='tasmota' and p.get('password') and 'password=' not in url:
        url+=('&' if '?' in url else '?')+urllib.parse.urlencode({'user':p.get('user') or 'admin','password':p['password']})
    return url

def mask_device(d):
    d=json.loads(json.dumps(d))
    for k in SECRET_KEYS:
        if d.get('params',{}).get(k): d['params'][k]=MASK
    return d

def merge_secrets(d,saved):
    old=next((x for x in saved if x['id']==d['id']),None); oldp=(old or {}).get('params',{})
    for k in SECRET_KEYS:
        if d['params'].get(k)==MASK: d['params'][k]=oldp.get(k,'')
    return d

def save_devices(devices):
    with LOCK:
        old=load(CFG,DEFAULT); old=old if isinstance(old,dict) else {}
        save(CFG,{'devices':devices,'hotend_objects':old.get('hotend_objects',[]),'hotend_discovered_at':old.get('hotend_discovered_at')})

# ---------------------------------------------------------------- protocols spoken by the plugin itself
import struct, base64, binascii

def _num(v,default):
    try: return int(float(v))
    except (TypeError, ValueError): return default

def _basic(user,password):
    return {'Authorization':'Basic '+base64.b64encode((str(user)+':'+str(password)).encode()).decode()} if user else {}

def _state(text):
    t=str(text).strip().lower()
    return 'on' if t in ('on','1','true','100','255') else 'off' if t in ('off','0','false') else 'unknown'

def _result(c,typ,action=None,state=None,extra=None):
    out={'ok':True,'device':c.get('id'),'protocol':typ}
    if action: out['action']=action
    if state is not None: out['state']=state
    if extra is not None: out['response']=extra
    return out

# ---- Home Assistant (REST)
def ha_target(c):
    p=c.get('params') or {}
    host=str(p.get('address') or '').strip().rstrip('/')
    if not host: raise RuntimeError('Enter the Home Assistant address')
    if not host.startswith(('http://','https://')):
        host=(p.get('protocol') or 'http')+'://'+host
        if p.get('port'): host+=':'+str(_num(p['port'],8123))
        elif host.count(':')<2: host+=':8123'
    ent=str(p.get('device') or p.get('entity_id') or '').strip()
    if not ent: raise RuntimeError('Enter the Home Assistant entity ID')
    if '.' not in ent: ent=(p.get('domain') or 'switch')+'.'+ent
    if not p.get('token'): raise RuntimeError('Enter the Home Assistant long-lived access token')
    return host,ent,{'Authorization':'Bearer '+str(p['token'])}

def ha_status(c):
    host,ent,h=ha_target(c)
    data=json.loads(req(host+'/api/states/'+urllib.parse.quote(ent,safe='.'),headers=h,timeout=5).decode() or '{}')
    return _result(c,'homeassistant',state=_state(data.get('state')),extra={'entity_id':ent,'state':data.get('state')})

def ha_action(c,action):
    host,ent,h=ha_target(c)
    raw=req(host+'/api/services/homeassistant/turn_'+action,'POST',{'entity_id':ent},headers=h,timeout=6)
    return _result(c,'homeassistant',action,extra=raw.decode('utf-8','replace')[:300])

# ---- MQTT (small built-in client, MQTT 3.1.1, no TLS)
def _vlen(n):
    out=bytearray()
    while True:
        b=n%128; n//=128
        out.append(b|(128 if n else 0))
        if not n: return bytes(out)

def _mstr(x):
    x=x if isinstance(x,bytes) else str(x).encode()
    return struct.pack('>H',len(x))+x

def _recv(sock,n):
    buf=b''
    while len(buf)<n:
        chunk=sock.recv(n-len(buf))
        if not chunk: raise RuntimeError('MQTT connection closed')
        buf+=chunk
    return buf

def _mpacket(sock):
    first=_recv(sock,1)[0]; mult=1; length=0
    while True:
        b=_recv(sock,1)[0]; length+=(b&127)*mult; mult*=128
        if not b&128: break
    return first,_recv(sock,length) if length else b''

def mqtt_open(p,timeout=5):
    host=str(p.get('broker') or '').strip()
    if not host: raise RuntimeError('Enter the MQTT broker address')
    ip=lan_ip('http://'+host)
    sock=socket.create_connection((str(ip),_num(p.get('port'),1883)),timeout)
    sock.settimeout(timeout)
    user=str(p.get('username') or ''); pw=str(p.get('password') or '')
    flags=0x02|(0x80 if user else 0)|(0x40 if (user and pw) else 0)
    vh=_mstr(b'MQTT')+bytes([4,flags])+struct.pack('>H',30)
    body=_mstr('ocpm-'+secrets.token_hex(4))+(_mstr(user) if user else b'')+(_mstr(pw) if (user and pw) else b'')
    sock.sendall(bytes([0x10])+_vlen(len(vh)+len(body))+vh+body)
    first,data=_mpacket(sock)
    if first>>4!=2 or len(data)<2 or data[1]!=0:
        sock.close(); raise RuntimeError('MQTT broker refused the connection (code %s)'%(data[1] if len(data)>1 else '?'))
    return sock

def mqtt_publish(p,topic,payload,retain=False):
    sock=mqtt_open(p)
    try:
        body=_mstr(topic)+str(payload).encode()
        sock.sendall(bytes([0x30|(1 if retain else 0)])+_vlen(len(body))+body)
        sock.sendall(bytes([0xE0,0x00]))
    finally: sock.close()

def mqtt_last(p,topic,wait=2.5):
    """Payload of the retained / next message on topic, or None."""
    sock=mqtt_open(p)
    try:
        body=struct.pack('>H',1)+_mstr(topic)+b'\x00'
        sock.sendall(bytes([0x82])+_vlen(len(body))+body)
        end=time.time()+wait
        while time.time()<end:
            sock.settimeout(max(0.2,end-time.time()))
            try: first,data=_mpacket(sock)
            except socket.timeout: return None
            if first>>4==3:
                tl=struct.unpack('>H',data[:2])[0]; off=2+tl+(2 if (first>>1)&3 else 0)
                return data[off:].decode('utf-8','replace')
        return None
    finally:
        try: sock.sendall(bytes([0xE0,0x00]))
        except OSError: pass
        sock.close()

def mqtt_parse_state(text,state_on):
    if text is None: return 'unknown'
    t=text.strip()
    try:
        obj=json.loads(t)
        if isinstance(obj,dict):
            for k in ('state','STATE','POWER','power','val'):
                if k in obj: t=str(obj[k]); break
    except ValueError: pass
    on=str(state_on or 'ON').strip().lower()
    t=t.strip().strip('"').lower()
    return 'on' if t==on else 'off' if t in ('off','0','false','closed') or (t and t!=on) else 'unknown'

def mqtt_status(c):
    p=c.get('params') or {}; topic=str(p.get('state_topic') or '').strip()
    if not topic: return _result(c,'mqtt',state='unknown',extra='No state topic configured')
    return _result(c,'mqtt',state=mqtt_parse_state(mqtt_last(p,topic),p.get('state_on')))

def mqtt_action(c,action):
    p=c.get('params') or {}; topic=str(p.get('command_topic') or '').strip()
    if not topic: raise RuntimeError('Enter the MQTT command topic')
    payload=p.get('payload_on' if action=='on' else 'payload_off') or ('ON' if action=='on' else 'OFF')
    mqtt_publish(p,topic,payload,retain=str(p.get('retain','')).lower()=='true')
    return _result(c,'mqtt',action)

# ---- TP-Link Kasa (legacy local protocol, port 9999)
def _kenc(text):
    key=171; out=bytearray()
    for ch in text.encode(): key^=ch; out.append(key)
    return bytes(out)

def _kdec(data):
    key=171; out=bytearray()
    for ch in data: out.append(key^ch); key=ch
    return out.decode('utf-8','replace')

def kasa_call(p,message):
    host=str(p.get('address') or '').strip()
    if not host: raise RuntimeError('Enter the Kasa device address')
    ip=lan_ip('http://'+host)
    sock=socket.create_connection((str(ip),_num(p.get('port'),9999)),5); sock.settimeout(5)
    try:
        payload=_kenc(json.dumps(message))
        sock.sendall(struct.pack('>I',len(payload))+payload)
        n=struct.unpack('>I',_recv(sock,4))[0]
        if n>65536: raise RuntimeError('Invalid Kasa reply')
        return json.loads(_kdec(_recv(sock,n)))
    finally: sock.close()

def kasa_status(c):
    p=c.get('params') or {}; info=kasa_call(p,{'system':{'get_sysinfo':{}}}).get('system',{}).get('get_sysinfo',{})
    child=str(p.get('output_id') or '').strip()
    if child and info.get('children'):
        for ch in info['children']:
            if str(ch.get('id')).endswith(child): return _result(c,'tplink_smartplug',state='on' if ch.get('state') else 'off')
        raise RuntimeError('Kasa child outlet not found: '+child)
    if 'relay_state' not in info: raise RuntimeError('Unexpected Kasa reply (newer firmware with login is not supported)')
    return _result(c,'tplink_smartplug',state='on' if info['relay_state'] else 'off')

def kasa_action(c,action):
    p=c.get('params') or {}; msg={'system':{'set_relay_state':{'state':1 if action=='on' else 0}}}
    child=str(p.get('output_id') or '').strip()
    if child:
        info=kasa_call(p,{'system':{'get_sysinfo':{}}}).get('system',{}).get('get_sysinfo',{})
        ids=[ch['id'] for ch in info.get('children',[]) if str(ch.get('id')).endswith(child)]
        if not ids: raise RuntimeError('Kasa child outlet not found: '+child)
        msg['context']={'child_ids':ids}
    r=kasa_call(p,msg).get('system',{}).get('set_relay_state',{})
    if r.get('err_code',0)!=0: raise RuntimeError('Kasa error '+str(r.get('err_code')))
    return _result(c,'tplink_smartplug',action)

# ---- Philips Hue bridge (API v1 over HTTP)
def hue_base(c):
    p=c.get('params') or {}
    a=addr(p)
    if not a: raise RuntimeError('Enter the Hue bridge address')
    if p.get('port') and a.count(':')<2: a+=':'+str(_num(p['port'],80))
    key=str(p.get('api_key') or '').strip(); dev=str(p.get('device_id') or '').strip()
    if not key or not dev: raise RuntimeError('Enter the Hue application key and the light/group ID')
    group=str(p.get('device_type') or 'light').lower()=='group'
    ident=urllib.parse.quote(dev,safe='')
    return a+'/api/'+urllib.parse.quote(key,safe='')+('/groups/' if group else '/lights/')+ident,group

def hue_status(c):
    url,group=hue_base(c); d=json.loads(req(url,timeout=5).decode() or '{}')
    if isinstance(d,list): raise RuntimeError('Hue: '+str(d[0].get('error',{}).get('description','error')))
    st=(d.get('state') or {}); on=st.get('all_on') if group else st.get('on')
    return _result(c,'hue',state='on' if on else 'off')

def hue_action(c,action):
    url,group=hue_base(c)
    r=json.loads(req(url+('/action' if group else '/state'),'PUT',{'on':action=='on'},timeout=6).decode() or '[]')
    if isinstance(r,list) and r and 'error' in r[0]: raise RuntimeError('Hue: '+str(r[0]['error'].get('description')))
    return _result(c,'hue',action)

# ---- Samsung SmartThings (cloud API: the only fixed public host allowed)
ST_HOST='api.smartthings.com'
def st_url(c):
    p=c.get('params') or {}; dev=str(p.get('device') or '').strip()
    if not dev or not p.get('token'): raise RuntimeError('Enter the SmartThings device ID and token')
    return 'https://'+ST_HOST+'/v1/devices/'+urllib.parse.quote(dev,safe='-'),{'Authorization':'Bearer '+str(p['token'])}

def smartthings_status(c):
    url,h=st_url(c); d=json.loads(req(url+'/status',headers=h,timeout=8,allow=(ST_HOST,)).decode() or '{}')
    value=(((d.get('components') or {}).get('main') or {}).get('switch') or {}).get('switch',{}).get('value')
    return _result(c,'smartthings',state=_state(value))

def smartthings_action(c,action):
    url,h=st_url(c)
    req(url+'/commands','POST',{'commands':[{'component':'main','capability':'switch','command':action}]},headers=h,timeout=8,allow=(ST_HOST,))
    return _result(c,'smartthings',action)

# ---- HomeSeer (JSON API)
def homeseer_call(c,params):
    p=c.get('params') or {}; a=addr(p)
    if not a or not str(p.get('device') or '').strip(): raise RuntimeError('Enter the HomeSeer address and device reference')
    q=dict(params,ref=str(p['device']).strip())
    return json.loads(req(a+'/JSON?'+urllib.parse.urlencode(q),headers=_basic(p.get('user'),p.get('password')),timeout=6).decode() or '{}')

def homeseer_status(c):
    d=homeseer_call(c,{'request':'getstatus'}); devs=d.get('Devices') or []
    if not devs: raise RuntimeError('HomeSeer device not found')
    return _result(c,'homeseer',state='on' if float(devs[0].get('value') or 0)>0 else 'off')

def homeseer_action(c,action):
    homeseer_call(c,{'request':'controldevicebylabel','label':'On' if action=='on' else 'Off'})
    return _result(c,'homeseer',action)

# ---- Loxone (v1 HTTP)
def loxone_call(c,suffix=''):
    p=c.get('params') or {}; a=addr(p); out=str(p.get('output_id') or '').strip()
    if not a or not out: raise RuntimeError('Enter the Loxone address and output ID')
    return req(a+'/dev/sps/io/'+urllib.parse.quote(out,safe='')+suffix,headers=_basic(p.get('user'),p.get('password')),timeout=6).decode('utf-8','replace')

def loxone_status(c):
    m=re.search(r'value="([^"]*)"',loxone_call(c))
    return _result(c,'loxonev1',state=_state(m.group(1)) if m else 'unknown')

def loxone_action(c,action):
    loxone_call(c,'/'+('On' if action=='on' else 'Off')); return _result(c,'loxonev1',action)

# ---- Klipper objects, through Moonraker's G-code / objects API (no [power] section needed)
KOBJ=re.compile(r'^(output_pin|fan_generic)\s+([A-Za-z0-9_]{1,48})$')
def klipper_obj(c):
    m=KOBJ.match(str((c.get('params') or {}).get('object_name') or '').strip())
    if not m: raise RuntimeError('Klipper object must look like "output_pin NAME" or "fan_generic NAME"')
    return m.group(1),m.group(2)

def klipper_status(c):
    kind,name=klipper_obj(c)
    d=mr(c,'/printer/objects/query?'+urllib.parse.quote(kind+' '+name)).get('result',{}).get('status',{}).get(kind+' '+name,{})
    value=d.get('value') if kind=='output_pin' else d.get('speed')
    return _result(c,'klipper_device',state='unknown' if value is None else ('on' if float(value)>0 else 'off'))

def klipper_action(c,action):
    kind,name=klipper_obj(c); v='1' if action=='on' else '0'
    script=('SET_PIN PIN=%s VALUE=%s' if kind=='output_pin' else 'SET_FAN_SPEED FAN=%s SPEED=%s')%(name,v)
    mr(c,'/printer/gcode/script',{'script':script})
    return _result(c,'klipper_device',action)

# ---- your own Klipper macros (e.g. the ones that already switch an ESPHome plug), run through Moonraker
_MACROS={'t':0,'v':[]}
def list_macros(c=None,fresh=False):
    """Names of the G-code macros Klipper has loaded (hidden ones starting with _ are left out)."""
    if not fresh and time.time()-_MACROS['t']<20: return _MACROS['v']
    objs=json.loads(req(moonraker_base()+'/printer/objects/list',timeout=5).decode() or '{}').get('result',{}).get('objects',[])
    names=sorted({str(o)[len('gcode_macro '):] for o in objs if str(o).startswith('gcode_macro ') and not str(o).split(' ',1)[1].startswith('_')})
    _MACROS['t']=time.time(); _MACROS['v']=names; return names

def run_macro(c,name):
    name=str(name or '').strip()
    if not name: raise RuntimeError('Choose the macro first')
    if name not in list_macros():
        if name not in list_macros(fresh=True): raise RuntimeError('Macro not found in Klipper: '+name)
    mr(c,'/printer/gcode/script',{'script':name})

def macro_status(c):
    obj=str((c.get('params') or {}).get('status_object') or '').strip()
    if obj: return dict(klipper_status({'id':c.get('id'),'params':{'object_name':obj}}),protocol='klipper_macro')
    return _result(c,'klipper_macro',state='unknown',extra='No status object configured: the state is not readable')

def macro_action(c,action):
    run_macro(c,(c.get('params') or {}).get('on_macro' if action=='on' else 'off_macro'))
    return _result(c,'klipper_macro',action)

# ---- an existing Moonraker power device (GPIO, RF, USB hub ... defined by you in moonraker.conf)
def mdev_name(c):
    n=str((c.get('params') or {}).get('device_name') or '').strip()
    if not n: raise RuntimeError('Enter the name of the existing Moonraker power device')
    return urllib.parse.quote(n,safe='')

def mdev_status(c):
    d=mr(c,'/machine/device_power/device?device='+mdev_name(c)).get('result') or {}
    return _result(c,'moonraker_device',state=_state(next(iter(d.values()),'unknown')))

def mdev_action(c,action):
    mr(c,'/machine/device_power/device?device='+mdev_name(c)+'&action='+action,{}); return _result(c,'moonraker_device',action)

# ---- Zigbee2MQTT (through the MQTT broker, topic <base>/<friendly name>/set)
def z2m_topics(c):
    p=c.get('params') or {}; name=str(p.get('friendly_name') or '').strip().strip('/')
    if not name: raise RuntimeError('Enter the Zigbee2MQTT friendly name')
    base=str(p.get('base_topic') or 'zigbee2mqtt').strip().strip('/')
    return p,base+'/'+name

def z2m_status(c):
    p,t=z2m_topics(c); raw=mqtt_last(p,t)
    try: s=json.loads(raw).get('state') if raw else None
    except Exception: s=None
    return _result(c,'zigbee2mqtt',state=_state(s) if s else 'unknown')

def z2m_action(c,action):
    p,t=z2m_topics(c); mqtt_publish(p,t+'/set',json.dumps({'state':action.upper()}))
    return _result(c,'zigbee2mqtt',action)

# ---- openHAB (REST, item command)
def oh_target(c):
    p=c.get('params') or {}; a=addr(p); item=str(p.get('item') or '').strip()
    if not a or not re.fullmatch(r'[A-Za-z0-9_]{1,80}',item): raise RuntimeError('Enter the openHAB address and a valid item name')
    h={}
    if p.get('token'): h['Authorization']='Bearer '+str(p['token'])
    elif p.get('user'): h.update(_basic(p.get('user'),p.get('password')))
    return a,item,h

def openhab_status(c):
    a,item,h=oh_target(c)
    return _result(c,'openhab',state=_state(req(a+'/rest/items/'+item+'/state',headers=h,timeout=5).decode()))

def openhab_action(c,action):
    a,item,h=oh_target(c)
    req(a+'/rest/items/'+item,'POST',action.upper().encode(),headers=dict(h,**{'Content-Type':'text/plain'}),timeout=6)
    return _result(c,'openhab',action)

# ---- Domoticz (JSON API)
def dz_target(c):
    p=c.get('params') or {}; a=addr(p); idx=str(p.get('idx') or '').strip()
    if not a or not idx.isdigit(): raise RuntimeError('Enter the Domoticz address and the numeric device idx')
    return a,idx,_basic(p.get('user'),p.get('password'))

def domoticz_status(c):
    a,idx,h=dz_target(c)
    d=json.loads(req(a+'/json.htm?type=command&param=getdevices&rid='+idx,headers=h,timeout=5).decode() or '{}')
    r=(d.get('result') or [{}])[0]
    return _result(c,'domoticz',state=_state(str(r.get('Status','')).split()[0] if r.get('Status') else 'x'))

def domoticz_action(c,action):
    a,idx,h=dz_target(c)
    d=json.loads(req(a+'/json.htm?type=command&param=switchlight&idx=%s&switchcmd=%s'%(idx,'On' if action=='on' else 'Off'),headers=h,timeout=6).decode() or '{}')
    if d.get('status')!='OK': raise RuntimeError('Domoticz: '+str(d.get('status') or 'no answer'))
    return _result(c,'domoticz',action)

# ---- ioBroker (simple-api adapter)
def iob_target(c):
    p=c.get('params') or {}; a=addr(p); oid=str(p.get('object_id') or '').strip()
    if not a or not re.fullmatch(r'[A-Za-z0-9_.\-]{1,200}',oid): raise RuntimeError('Enter the ioBroker simple-api address (e.g. 192.168.1.5:8087) and the state ID')
    return a,urllib.parse.quote(oid,safe='.'),_basic(p.get('user'),p.get('password'))

def iobroker_status(c):
    a,oid,h=iob_target(c)
    return _result(c,'iobroker',state=_state(req(a+'/getPlainValue/'+oid,headers=h,timeout=5).decode().strip('"')))

def iobroker_action(c,action):
    a,oid,h=iob_target(c)
    req(a+'/set/'+oid+'?value='+('true' if action=='on' else 'false'),headers=h,timeout=6)
    return _result(c,'iobroker',action)

# ---- Sonoff DIY mode (local HTTP, no cloud)
def sonoff_call(c,path,data):
    p=c.get('params') or {}; a=addr(p)
    if not a: raise RuntimeError('Enter the Sonoff address')
    if a.count(':')<2: a+=':'+str(_num(p.get('port'),8081))
    return json.loads(req(a+path,'POST',{'deviceid':str(p.get('device_id') or ''),'data':data},timeout=6).decode() or '{}')

def sonoff_status(c):
    d=sonoff_call(c,'/zeroconf/info',{}); return _result(c,'sonoff_diy',state=_state((d.get('data') or {}).get('switch')))

def sonoff_action(c,action):
    d=sonoff_call(c,'/zeroconf/switch',{'switch':action})
    if d.get('error') not in (0,None): raise RuntimeError('Sonoff error '+str(d.get('error')))
    return _result(c,'sonoff_diy',action)

# ---- Wake-on-LAN (ON only)
def _lan_target(host):
    ip=ipaddress.ip_address(host)
    if ip.version!=4 or not (ip.is_private or ip.is_link_local or host=='255.255.255.255'): raise RuntimeError('Broadcast address must be a LAN address')
    return host

def wol_probe(p):
    host=str(p.get('check_host') or '').strip()
    if not host: return 'unknown'
    ip=resolve_ip(host) if host.endswith('.local') else None
    h=str(ip) if ip else host; lan_ip('http://'+h)
    try: socket.create_connection((h,_num(p.get('check_port'),22)),timeout=2).close(); return 'on'
    except OSError: return 'off'

def wol_status(c): return _result(c,'wol',state=wol_probe(c.get('params') or {}))

def wol_action(c,action):
    if action!='on': raise RuntimeError('Wake-on-LAN can only turn ON: use "Shut down host" or a plug for OFF')
    p=c.get('params') or {}; mac=re.sub(r'[^0-9A-Fa-f]','',str(p.get('mac') or ''))
    if len(mac)!=12: raise RuntimeError('Enter a valid MAC address')
    bc=_lan_target(str(p.get('broadcast') or '255.255.255.255').strip()); pkt=b'\xff'*6+bytes.fromhex(mac)*16
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
    try: s.sendto(pkt,(bc,_num(p.get('port'),9)))
    finally: s.close()
    return _result(c,'wol',action)

# ---- Clean shutdown of another Linux host (the SBC) through its Moonraker
def shutdown_base(c):
    p=c.get('params') or {}
    if (p.get('target') or 'sbc')=='sbc':
        ip=resolve_sbc_ip()
        if not ip: raise RuntimeError('SBC not found: '+remote_host())
        return 'http://'+ip+':7125'
    h=str(p.get('address') or '').strip().replace('http://','').replace('https://','').rstrip('/')
    if not h or h.split(':')[0] in ('localhost','127.0.0.1','::1'): raise RuntimeError('Enter the LAN address of the other host (not this printer)')
    return 'http://'+(h if ':' in h else h+':7125')

def shutdown_status(c):
    return _result(c,'shutdown_host',state='on' if mr_alive(shutdown_base(c)) else 'off')

def shutdown_action(c,action):
    if action!='off': raise RuntimeError('This device can only shut the host down: use Wake-on-LAN or a plug to turn it on')
    b=shutdown_base(c)
    if mr_printing(b): raise RuntimeError('Shutdown blocked: that host is printing')
    req(b+'/machine/shutdown','POST',{},timeout=8); return _result(c,'shutdown_host',action)

NATIVE={'homeassistant':(ha_status,ha_action),'mqtt':(mqtt_status,mqtt_action),'tplink_smartplug':(kasa_status,kasa_action),
        'hue':(hue_status,hue_action),'smartthings':(smartthings_status,smartthings_action),'homeseer':(homeseer_status,homeseer_action),
        'loxonev1':(loxone_status,loxone_action),'klipper_device':(klipper_status,klipper_action),'klipper_macro':(macro_status,macro_action),'moonraker_device':(mdev_status,mdev_action),
        'zigbee2mqtt':(z2m_status,z2m_action),'openhab':(openhab_status,openhab_action),'domoticz':(domoticz_status,domoticz_action),'iobroker':(iobroker_status,iobroker_action),
        'sonoff_diy':(sonoff_status,sonoff_action),'wol':(wol_status,wol_action),'shutdown_host':(shutdown_status,shutdown_action)}
SUPPORTED=('tasmota','shelly','shelly_http','esphome','http','wled')+tuple(NATIVE)

def direct_device_status(c):
    """Read the physical device directly, without Moonraker device_power."""
    p = c.get('params') or {}
    typ = c.get('device_type', '')
    if typ in NATIVE: return NATIVE[typ][0](c)
    if typ not in SUPPORTED: raise RuntimeError('Protocol "'+str(typ)+'" is not supported by this plugin')
    url = str(p.get('status_url') or '').strip()

    if typ == 'wled' and not url:
        address = str(p.get('address') or '').strip().rstrip('/')
        if address:
            if not address.startswith(('http://','https://')): address='http://'+address
            url = address + '/json/state'

    if typ == 'shelly' and not url:
        address = addr(p)
        if address:
            url = address + '/status'

    if not url:
        raise RuntimeError('No direct status URL is configured for this protocol/device')

    headers = {}
    if p.get('token'):
        headers['Authorization'] = 'Bearer ' + str(p['token'])

    raw = req(tasmota_auth(url, p, typ), 'GET', headers=headers, timeout=5)
    body = raw.decode('utf-8', 'replace').strip()
    try:
        data = json.loads(body)
    except Exception:
        data = {'response': body}

    state = None
    if typ == 'wled' and isinstance(data, dict) and isinstance(data.get('on'), bool):
        state = 'on' if data['on'] else 'off'
    if isinstance(data, dict):
        if isinstance(data.get('value'), bool):
            state = 'on' if data['value'] else 'off'
        elif isinstance(data.get('output'), bool):
            state = 'on' if data['output'] else 'off'
        else:
            for obj in (data, data.get('StatusSTS', {}), data.get('StatusSNS', {})):
                if not isinstance(obj, dict):
                    continue
                for key, value in obj.items():
                    if re.fullmatch(r'POWER[0-9]*', str(key)):
                        state = str(value).lower()
                        break
                if state:
                    break
        if state is None and isinstance(data.get('switch'), dict):
            value = data['switch'].get('output')
            if isinstance(value, bool):
                state = 'on' if value else 'off'

    return {'ok': True, 'device': c.get('id'), 'protocol': typ,
            'state': state or 'unknown', 'response': data}


def direct_device_action(c, action):
    """Command the physical device directly using its configured protocol URLs."""
    if action not in ('on', 'off'):
        raise ValueError('Invalid action')

    p = c.get('params') or {}
    typ = c.get('device_type', '')
    if typ in NATIVE: return NATIVE[typ][1](c, action)
    if typ not in SUPPORTED: raise RuntimeError('Protocol "'+str(typ)+'" is not supported by this plugin')

    if typ == 'wled':
        address = str(p.get('address') or '').strip().rstrip('/')
        if not address: raise RuntimeError('Enter the WLED device address')
        if not address.startswith(('http://','https://')): address='http://'+address
        url = str(p.get(action + '_url') or (address + '/json/state')).strip()
        payload = json.dumps({'on': action == 'on'}).encode('utf-8')
        raw = req(url, 'POST', data=payload,
                  headers={'Content-Type':'application/json'}, timeout=6)
        return {'ok':True,'action':action,'device':c.get('id'),
                'protocol':'wled','response':raw.decode('utf-8','replace')[:500]}

    url = str(p.get(action + '_url') or '').strip()
    method = 'POST' if typ == 'esphome' else 'GET'

    if typ == 'shelly' and not url:
        address = addr(p)
        relay = str(p.get('output_id') or '0')
        if address:
            url = address + '/relay/' + urllib.parse.quote(relay, safe='') + '?turn=' + action

    if not url:
        raise RuntimeError('Direct control is not available for this device yet. Save and apply it, then use Test Moonraker.')

    headers = {}
    if p.get('token'):
        headers['Authorization'] = 'Bearer ' + str(p['token'])

    raw = req(tasmota_auth(url, p, typ), method, headers=headers, timeout=6)
    return {'ok': True, 'action': action, 'device': c.get('id'),
            'protocol': typ, 'response': raw.decode('utf-8', 'replace')[:500]}


def direct_power(c, action):
    """Manual device action; WLED is virtual and bypasses printer power protection."""
    if c.get('device_type') == 'wled':
        return direct_device_action(c, action)
    if action == 'off' and c.get('protect_off', True):
        st = printer_status(c)
        if not st.get('ok'):
            raise RuntimeError('Moonraker unavailable: refusing power off')
        if st.get('print') not in ALLOWED_OFF:
            raise RuntimeError('Power off blocked: printer state is ' + str(st.get('print')))
        if not all_hotends_cool(st, c.get('hotend_threshold', 50)):
            raise RuntimeError('Power off blocked: every detected hotend must be available, target off and below threshold')
        if c.get('use_bed') and (
            st.get('bed') is None or
            float(st['bed']) > float(c.get('bed_threshold', 45)) or
            float(st.get('bed_target') or 0) > 0
        ):
            raise RuntimeError('Power off blocked: heated bed is not cool')
    return direct_device_action(c, action)

def local_ipv4(peer_ip=None):
    # Always resolve the Creator SOC hostname through the existing mDNS resolver.
    address=resolve_ip('opencreatorsoc.local')
    return str(address) if address and address.version==4 else None

def soc_status():
    return {'name':'opencreatorsoc.local','hostname':socket.gethostname(),'ip':local_ipv4()}

def sbc_status():
    ip=resolve_sbc_ip()
    if not ip: return {'name':remote_host(),'available':False,'ip':None,'moonraker':False,'error':remote_host()+' not resolved'}
    base='http://'+ip+':7125'
    try:
        info=json.loads(req(base+'/server/info',timeout=3).decode() or '{}').get('result',{})
        out={'name':remote_host(),'available':True,'ip':ip,'moonraker':True,'klippy_state':info.get('klippy_state','unknown'),'print':'unknown','hotends':[],'bed':None}
        try:
            objects=json.loads(req(base+'/printer/objects/list',timeout=3).decode() or '{}').get('result',{}).get('objects',[])
            names=sorted((n for n in objects if HOTEND_RE.fullmatch(str(n))), key=lambda n:(0 if n=='extruder' else int(n[len('extruder'):] or 0)))
            query='?print_stats&heater_bed&'+'&'.join(urllib.parse.quote(n,safe='') for n in names)
            data=json.loads(req(base+'/printer/objects/query'+query,timeout=3).decode() or '{}').get('result',{}).get('status',{})
            out['print']=data.get('print_stats',{}).get('state','unknown')
            out['hotends']=[{'name':n,'temperature':data.get(n,{}).get('temperature'),'target':data.get(n,{}).get('target'),'available':n in data} for n in names]
            out['hotend_count']=len(names)
            out['bed']=data.get('heater_bed',{}).get('temperature')
        except Exception as exc: out['query_error']=str(exc)
        return out
    except Exception as exc: return {'name':remote_host(),'available':True,'ip':ip,'moonraker':False,'error':str(exc)}

def meter_kwh(c):
    p=c.get('params',{})

    # Prefer an optional Moonraker energy sensor when it is available.
    name=str(p.get('meter_sensor_name','power_meter')).strip()
    param=p.get('meter_parameter','energy')
    if name:
        try:
            data=mr(c,'/printer/objects/query?sensor%20'+urllib.parse.quote(name,safe=''))
            value=data.get('result',{}).get('status',{}).get('sensor '+name,{}).get(param)
            if value is not None:
                value=float(value)
                return value/1000.0 if p.get('meter_unit')=='Wh' else value
        except Exception:
            pass

    # No Moonraker sensor: use the optional HTTP meter instead.
    url=p.get('meter_url','').strip()
    if not url:
        return None

    headers={'Authorization':'Bearer '+p['meter_token']} if p.get('meter_token') else {}
    raw=req(url,headers=headers,timeout=4).decode().strip()
    try:
        obj=json.loads(raw)
    except ValueError:
        value=float(raw)
        return value/1000.0 if p.get('meter_unit')=='Wh' else value

    value=obj
    for part in p.get('meter_json_path','energy').split('.'):
        if isinstance(value,dict):
            value=value[part]
        elif isinstance(value,list):
            value=value[int(part)]
        else:
            raise RuntimeError('Invalid energy JSON path')
    value=float(value)
    return value/1000.0 if p.get('meter_unit','kWh')=='Wh' else value

def record_print_energy(start_kwh,end_kwh,c):
    delta=max(0.0,end_kwh-start_kwh); data=load(STATE,{})
    records=data.setdefault('devices',{}).setdefault(c['id'],[])
    item={'timestamp':int(time.time()),'energy_kwh':round(delta,6),'cost':round(delta*float(c.get('price_kwh',0)),4),'currency':c.get('currency','EUR')}
    records.append(item); data['devices'][c['id']]=records[-200:]; data['last_print_by_device']=data.setdefault('last_print_by_device',{}); data['last_print_by_device'][c['id']]=item
    save(STATE,data)

def automation_action(d, action):
    return direct_power(d, action)


def worker():
    runtime={}

    # Run startup actions once when this Power Manager process starts.
    try:
        initial=[d for d in cfg()['devices'] if d.get('enabled')]
        startup_on=[d for d in initial if d.get('startup_action')=='on']
        startup_off=[d for d in initial if d.get('startup_action')=='off']
        for d in startup_on:
            try: automation_action(d,'on')
            except Exception as exc: print('Startup ON failed for '+d['id']+': '+str(exc),flush=True)
        for d in startup_off:
            try: automation_action(d,'off')
            except Exception as exc: print('Startup OFF failed for '+d['id']+': '+str(exc),flush=True)
    except Exception as exc:
        print('Startup actions failed: '+str(exc),flush=True)

    while not STOP.wait(5):
        try:
            c=cfg()
            devices=[d for d in c['devices'] if d.get('enabled')]
            if not devices: continue

            try:
                shared_status = printer_status(devices[0])
            except Exception as exc:
                shared_status = {'ok':False,'print':'unknown','error':str(exc)}
            statuses = {'shared':shared_status}

            on_actions=[]
            off_actions=[]
            delayed_off=[]

            for d in devices:
                r=runtime.setdefault(d['id'],{
                    'last_state':None,'was_printing':False,
                    'cooling_since':None,'print_start_kwh':None,
                    'start_pending_action':None,'finish_pending_action':None
                })
                shared=statuses['shared']
                state=shared.get('print','unknown')
                if not shared.get('ok'):
                    r['cooling_since']=None
                    r['last_state']=state
                    continue

                prev=r['last_state']
                started=(state=='printing' and prev not in ('printing','paused'))
                finished=(prev in ('printing','paused') and
                          state in ('complete','cancelled','idle','standby','error'))

                if state=='printing':
                    r['was_printing']=True

                if started:
                    r['start_pending_action']=d.get('print_start_action','none')
                    r['cooling_since']=None

                if r.get('start_pending_action') in ('on','off'):
                    if state in ('printing','paused') and event_temperature_met(
                        shared,d.get('print_start_hotend_threshold',0),
                        d.get('print_start_bed_threshold',0),d.get('use_bed',False),True):
                        if r['start_pending_action']=='on': on_actions.append(d)
                        else: off_actions.append(d)
                        r['start_pending_action']=None
                    elif state not in ('printing','paused'):
                        r['start_pending_action']=None

                if d.get('energy_enabled') and (started or finished):
                    try:
                        current=meter_kwh(d)
                        if started: r['print_start_kwh']=current
                        if finished and r.get('print_start_kwh') is not None and current is not None:
                            record_print_energy(r['print_start_kwh'],current,d)
                    except Exception as exc:
                        log('energy meter failed for '+d['id']+': '+str(exc))
                    if finished: r['print_start_kwh']=None

                if finished:
                    r['finish_pending_action']=d.get('print_finished_action','none')
                    r['cooling_since']=None
                    r['was_printing']=True

                action=r.get('finish_pending_action')
                terminal=state in ('complete','cancelled','idle','standby','error')

                if terminal and action in ('on','off'):
                    temp_ok=event_temperature_met(
                        shared,
                        d.get('print_finished_hotend_threshold',0),
                        d.get('print_finished_bed_threshold',0),
                        d.get('use_bed',False),
                        False
                    )
                    if temp_ok:
                        if r['cooling_since'] is None:
                            r['cooling_since']=time.time()
                        if time.time()-r['cooling_since']>=d.get('print_finished_delay_seconds',60):
                            if action=='on':
                                on_actions.append(d)
                                r['finish_pending_action']=None
                                r['was_printing']=False
                                r['cooling_since']=None
                            elif d.get('device_type')=='wled':
                                off_actions.append(d)
                                r['finish_pending_action']=None
                                r['was_printing']=False
                                r['cooling_since']=None
                            else:
                                delayed_off.append(d)
                    else:
                        r['cooling_since']=None
                elif state in ('printing','paused'):
                    r['cooling_since']=None

                r['last_state']=state

            # Execute every ON before any OFF.
            for d in on_actions:
                try: automation_action(d,'on')
                except Exception as exc: print('Automatic ON failed for '+d['id']+': '+str(exc),flush=True)

            for d in off_actions:
                try: automation_action(d,'off')
                except Exception as exc: print('Automatic OFF failed for '+d['id']+': '+str(exc),flush=True)

            for d in delayed_off:
                rt=runtime[d['id']]
                if time.time()<rt.get('fail_until',0): continue
                try:
                    latest=printer_status(d)
                    if not latest.get('ok') or latest.get('print') not in ALLOWED_OFF:
                        continue
                    if d.get('device_type')!='wled' and d.get('protect_off',True):
                        if not all_hotends_cool(latest,d.get('hotend_threshold',50)):
                            continue
                        if d.get('use_bed') and (
                            latest.get('bed') is None or
                            float(latest['bed'])>float(d.get('bed_threshold',45)) or
                            float(latest.get('bed_target') or 0)>0
                        ):
                            continue
                    automation_action(d,'off')
                    rt['was_printing']=False; rt['cooling_since']=None; rt['finish_pending_action']=None; rt['fails']=0
                except Exception as exc:
                    rt['fails']=rt.get('fails',0)+1
                    rt['fail_until']=time.time()+min(300,10*2**min(rt['fails'],5))
                    log('Automatic cooldown OFF failed for '+d['id']+' (attempt '+str(rt['fails'])+', retry in '+str(int(rt['fail_until']-time.time()))+' s): '+str(exc))
        except Exception as exc:
            log('worker tick failed: '+str(exc))

# ---------------------------------------------------------------- legacy cleanup
LEGACY_RE=re.compile(r'# OPENCREATOR_POWER_MANAGER_BEGIN.*?# OPENCREATOR_POWER_MANAGER_END\s*',re.S)
def legacy_cleanup():
    """This plugin does NOT touch Moonraker. Only the marker block that pre-1.2 versions wrote into
    moonraker.conf is removed (uninstall), with a backup."""
    f=CFG_DIR/'moonraker.conf'
    try: text=f.read_text()
    except OSError: return False
    if '# OPENCREATOR_POWER_MANAGER_BEGIN' not in text: return False
    bak=f.with_suffix(f.suffix+'.ocpm.bak')
    if not bak.exists(): bak.write_text(text)
    f.write_text(LEGACY_RE.sub('',text).rstrip()+'\n'); print('Removed the old Power Manager block from '+str(f)+' (backup: '+str(bak)+')')
    return True

def remove_everything():
    print('Power Manager does not add anything to Moonraker.')
    if not legacy_cleanup(): print('Nothing to remove from moonraker.conf.')
    triggers=load_triggers()
    print('Macro triggers managed by this plugin: '+(', '.join('%s -> %s'%(t['macro'] or t['event'],t['device_id']) for t in triggers) if triggers else '(none)'))
    try:
        print(describe(apply_triggers([])))
        if triggers: save(TRIGGERS,{'triggers':triggers,'pending_restart':[],'todo':['SOC','SBC']})      # for the next installation
    except Exception as exc: print('Macro cleanup failed: '+str(exc)+' (the lines {action_respond_info("OCPM:...")} are harmless and can be deleted by hand)')

def apply_kept():
    raw=load(TRIGGERS,{})
    if not isinstance(raw,dict) or not raw.get('todo'): return
    triggers=load_triggers()
    if any(t['kind']=='macro' for t in triggers): print('Macros: '+describe(apply_triggers(triggers)))
    else: save_triggers(triggers)

def discover_device(d):
    """Protocol-aware discovery. Returns selectable entities with ready-to-use params."""
    d=normalize_device(d,0); p=d.get('params') or {}; typ=d.get('device_type','')
    address=str(p.get('address') or '').strip().rstrip('/')
    if not address and typ not in ('moonraker_device','klipper_device','klipper_macro','smartthings','zigbee2mqtt','mqtt'): raise ValueError('Enter the device address first')
    if address and not address.startswith(('http://','https://')): address='http://'+address
    found=[]
    def get_json(url,timeout=4,headers=None):
        raw=req(url,headers=headers,timeout=timeout)
        return json.loads(raw.decode('utf-8','replace') or '{}')
    if typ=='esphome':
        # ESPHome web_server publishes initial entity states as Server-Sent Events.
        lan_ip(address+'/events')
        request=urllib.request.Request(address+'/events',headers={'Accept':'text/event-stream','Cache-Control':'no-cache'})
        seen={}; current_event=''
        try:
            with urllib.request.urlopen(request,timeout=4) as response:
                deadline=time.time()+4
                while time.time()<deadline:
                    try: line=response.readline().decode('utf-8','replace').strip()
                    except Exception: break
                    if not line: continue
                    if line.startswith('event:'): current_event=line[6:].strip(); continue
                    if line.startswith('data:') and current_event=='state':
                        try: item=json.loads(line[5:].strip())
                        except Exception: continue
                        if item.get('domain')=='switch':
                            name_id=str(item.get('name_id') or '')
                            if name_id.startswith('switch/'): seen[name_id]=item
        except Exception as exc:
            if not seen: raise RuntimeError('ESPHome /events discovery failed: '+str(exc))
        for name_id,item in sorted(seen.items()):
            entity=name_id.split('/',1)[1]
            label=str(item.get('name') or entity)
            base=address+'/switch/'+urllib.parse.quote(entity,safe='')
            found.append({'id':item.get('id') or 'switch-'+entity,'label':label,'params':{
                'address':address,'entity_id':'switch/'+entity,
                'on_url':base+'/turn_on','off_url':base+'/turn_off','status_url':base,
                'request_template':"""{% if command in ["on", "off"] %}\n{% do http_request.set_method("POST") %}\n{% else %}\n{% do http_request.set_method("GET") %}\n{% endif %}\n{% do http_request.set_body(None) %}\n{% do http_request.send() %}""",
                'response_template':"""{% if command in ["on", "off"] %}\n{% do async_sleep(0.2) %}\n{% do http_request.set_method("GET") %}\n{% do http_request.set_body(None) %}\n{% do http_request.set_url(urls.status) %}\n{% set response = http_request.send() %}\n{% do response.raise_for_status() %}\n{% endif %}\n{% set resp = http_request.last_response().json() %}\n{% if resp.value %}on{% else %}off{% endif %}""",
            }})
    elif typ=='tasmota':
        password=p.get('password','')
        query=urllib.parse.urlencode({'cmnd':'Status 0'})
        url=address+'/cm?'+query
        data=get_json(tasmota_auth(url,p,typ))
        # Status 0 is the least expensive supported inventory endpoint.
        status=data.get('StatusSTS') or data.get('StatusSNS') or {}
        power_keys=[k for k in status if re.fullmatch(r'POWER[0-9]*',str(k))]
        if not power_keys and 'POWER' in data: power_keys=['POWER']
        if not power_keys:
            # Some firmware returns relay state only via Power command.
            data=get_json(tasmota_auth(address+'/cm?'+urllib.parse.urlencode({'cmnd':'Power'}),p,typ))
            power_keys=[k for k in data if re.fullmatch(r'POWER[0-9]*',str(k))]
        for key in power_keys:
            idx=key.replace('POWER','') or '1'; command='Power'+idx
            found.append({'id':idx,'label':'Relay '+idx,'params':{'address':address,'password':password,'output_id':idx,
                'on_url':address+'/cm?'+urllib.parse.urlencode({'cmnd':command+' On'}),
                'off_url':address+'/cm?'+urllib.parse.urlencode({'cmnd':command+' Off'}),
                'status_url':address+'/cm?'+urllib.parse.urlencode({'cmnd':command})}})
    elif typ in ('shelly','shelly_http'):
        data=get_json(address+'/status' if typ=='shelly' else address+'/rpc/Shelly.GetDeviceInfo')
        if typ=='shelly':
            relays=data.get('relays') or []
            for i,item in enumerate(relays):
                found.append({'id':str(i),'label':'Relay '+str(i),'params':{'address':address,'output_id':str(i)}})
        else:
            status=get_json(address+'/rpc/Switch.GetStatus?id=0')
            count=max(1,int(data.get('num_outputs') or 1))
            for i in range(count):
                found.append({'id':str(i),'label':'Switch '+str(i),'params':{'address':address,'output_id':str(i),
                    'on_url':address+'/rpc/Switch.Set?id='+str(i)+'&on=true','off_url':address+'/rpc/Switch.Set?id='+str(i)+'&on=false',
                    'status_url':address+'/rpc/Switch.GetStatus?id='+str(i),
                    'response_template':'{% set resp = http_request.last_response().json() %}{% if resp.output %}on{% else %}off{% endif %}'}})
    elif typ=='moonraker_device':
        names=json.loads(req(moonraker_base()+'/machine/device_power/devices',timeout=5).decode() or '{}').get('result',{}).get('devices',[])
        for x in names: found.append({'id':str(x.get('device')),'label':str(x.get('device'))+' ('+str(x.get('type'))+')','params':{'device_name':str(x.get('device'))}})
    elif typ=='klipper_device':
        objs=json.loads(req(moonraker_base()+'/printer/objects/list',timeout=5).decode() or '{}').get('result',{}).get('objects',[])
        for o in sorted(objs):
            if KOBJ.match(str(o)): found.append({'id':str(o),'label':str(o),'params':{'object_name':str(o)}})
    elif typ=='klipper_macro':
        for name in list_macros(fresh=True):
            found.append({'id':name,'label':name,'params':{'on_macro':name}})
    elif typ=='wled':
        info=get_json(address+'/json/info',timeout=5)
        state=get_json(address+'/json/state',timeout=5)
        name=str(info.get('name') or info.get('arch') or urllib.parse.urlsplit(address).hostname or 'WLED')
        found.append({'id':str(info.get('mac') or info.get('vid') or 'wled'), 'label':name+' (WLED · '+str((info.get('leds') or {}).get('count','?'))+' LEDs)',
            'params':{'address':address,'on_url':address+'/json/state','off_url':address+'/json/state','status_url':address+'/json/state'}})
    elif typ=='homeassistant':
        token=str(p.get('token') or '').strip()
        if not token: raise RuntimeError('Enter the Home Assistant long-lived access token first')
        host=address
        if not host.startswith(('http://','https://')):
            host=(p.get('protocol') or 'http')+'://'+host
            if p.get('port'): host+=':'+str(_num(p.get('port'),8123))
            elif host.count(':')<2: host+=':8123'
        states=get_json(host+'/api/states',timeout=8,headers={'Authorization':'Bearer '+token})
        for item in states if isinstance(states,list) else []:
            entity=str(item.get('entity_id') or '')
            domain=entity.split('.',1)[0] if '.' in entity else ''
            if domain not in ('switch','light','input_boolean'): continue
            label=str((item.get('attributes') or {}).get('friendly_name') or entity)
            found.append({'id':entity,'label':label+' ('+entity+')','params':{'address':host,'protocol':'http','port':0,'token':token,'device':entity,'domain':domain}})
    elif typ=='tplink_smartplug':
        kasa_host=urllib.parse.urlsplit(address).netloc or address
        info=kasa_call({'address':kasa_host,'port':p.get('port',9999)}, {'system':{'get_sysinfo':{}}}).get('system',{}).get('get_sysinfo',{})
        children=info.get('children') or []
        if children:
            for child in children:
                cid=str(child.get('id') or '')
                found.append({'id':cid,'label':str(child.get('alias') or cid)+' (outlet)', 'params':{'address':address,'port':p.get('port',9999),'output_id':cid}})
        elif 'relay_state' in info:
            found.append({'id':'main','label':str(info.get('alias') or info.get('model') or 'TP-Link Kasa')+' (main outlet)','params':{'address':address,'port':p.get('port',9999)}})
        else: raise RuntimeError('Kasa discovery: unsupported/newer login firmware')
    elif typ=='hue':
        key=str(p.get('api_key') or '').strip()
        if not key: raise RuntimeError('Enter the Hue bridge application key first (press the bridge link button and create the key)')
        lights=get_json(address+'/api/'+urllib.parse.quote(key,safe='')+'/lights',timeout=5)
        groups=get_json(address+'/api/'+urllib.parse.quote(key,safe='')+'/groups',timeout=5)
        for ident,item in (lights.items() if isinstance(lights,dict) else []):
            found.append({'id':str(ident),'label':str(item.get('name') or 'Light '+str(ident))+' (light)','params':{'address':address,'api_key':key,'device_id':str(ident),'device_type':'light'}})
        for ident,item in (groups.items() if isinstance(groups,dict) else []):
            if str(ident)=='0': continue
            found.append({'id':'group-'+str(ident),'label':str(item.get('name') or 'Group '+str(ident))+' (group)','params':{'address':address,'api_key':key,'device_id':str(ident),'device_type':'group'}})
    elif typ=='openhab':
        headers={}
        if p.get('token'): headers['Authorization']='Bearer '+str(p['token'])
        elif p.get('user'): headers.update(_basic(p.get('user'),p.get('password')))
        items=get_json(address+'/rest/items?type=Switch',timeout=6,headers=headers)
        for item in items if isinstance(items,list) else []:
            name=str(item.get('name') or '')
            if name: found.append({'id':name,'label':str(item.get('label') or name)+' ('+name+')','params':{'address':address,'item':name,'token':p.get('token',''),'user':p.get('user',''),'password':p.get('password','')}})
    elif typ=='domoticz':
        headers=_basic(p.get('user'),p.get('password'))
        data=get_json(address+'/json.htm?type=devices&filter=light&used=true&order=Name',timeout=6,headers=headers)
        for item in data.get('result') or []:
            idx=str(item.get('idx') or '')
            if idx.isdigit(): found.append({'id':idx,'label':str(item.get('Name') or 'Device '+idx)+' (idx '+idx+')','params':{'address':address,'idx':idx,'user':p.get('user',''),'password':p.get('password','')}})
    elif typ=='smartthings':
        token=str(p.get('token') or '').strip()
        if not token: raise RuntimeError('Enter the SmartThings personal access token first')
        data=json.loads(req('https://'+ST_HOST+'/v1/devices?count=200',headers={'Authorization':'Bearer '+token},timeout=8,allow=(ST_HOST,)).decode() or '{}')
        for item in data.get('items') or []:
            caps=[]
            for comp in item.get('components') or []:
                for cap in comp.get('capabilities') or []: caps.append(cap.get('id'))
            if 'switch' in caps:
                ident=str(item.get('deviceId') or '')
                found.append({'id':ident,'label':str(item.get('label') or item.get('name') or ident),'params':{'token':token,'device':ident}})
    elif typ=='zigbee2mqtt':
        topic=str(p.get('base_topic') or 'zigbee2mqtt').strip().strip('/')+'/bridge/devices'
        raw=mqtt_last(p,topic,wait=3)
        if not raw: raise RuntimeError('No retained Zigbee2MQTT bridge/devices message. Check broker settings and Zigbee2MQTT availability.')
        devices=json.loads(raw)
        for item in devices if isinstance(devices,list) else []:
            definition=item.get('definition') or {}; exposes=item.get('exposes') or []
            has_switch=any((e.get('type') in ('switch','light') or e.get('property')=='state') for e in exposes if isinstance(e,dict))
            if item.get('type')=='Coordinator' or not has_switch: continue
            name=str(item.get('friendly_name') or item.get('ieee_address') or '')
            if name: found.append({'id':name,'label':name+' (Zigbee2MQTT)','params':{'broker':p.get('broker'),'port':p.get('port',1883),'username':p.get('username',''),'password':p.get('password',''),'base_topic':p.get('base_topic') or 'zigbee2mqtt','friendly_name':name}})
    else:
        raise ValueError('Auto-discovery is not available for this protocol yet. Configure its fields manually.')
    if not found: raise RuntimeError('No controllable switch found on this device')
    return {'ok':True,'protocol':typ,'devices':found}

# ---------------------------------------------------------------- triggers: macro hook + printer events
TRIGGERS=DATA/'triggers.json'
EVENTS=[('print_started','Print started'),('print_paused','Print paused'),('print_resumed','Print resumed'),
        ('print_cancelled','Print cancelled'),('print_complete','Print complete'),('print_error','Print error'),
        ('homed','Homing complete (X, Y and Z)'),('klipper_error','Klipper error / shutdown'),('idle','Printer idle (idle timeout)')]
EVENT_IDS=[e[0] for e in EVENTS]
MACRO_RE=re.compile(r'^[A-Za-z0-9_]{1,64}$')
# The line this plugin adds to a macro; it prints "// OCPM:<device_id>:ON|OFF" in the console and nothing else.
MARK_RE=re.compile(r'^[ \t]*\{action_respond_info\("OCPM:[A-Za-z0-9_-]{1,64}:(?:ON|OFF)"\)\}[ \t]*\r?\n?',re.M)
TAG_RE=re.compile(r'OCPM:([A-Za-z0-9_-]{1,64}):(ON|OFF)')
TSTATE={'state':'idle','message':'','time':0}
LAST={}
TLOCK=threading.RLock()

def log(msg): print('[power-manager] '+str(msg),flush=True)

def sanitize_triggers(raw,devices,strict=True):
    ids=set(); out=[]; known={d['id'] for d in devices}
    for t in (raw if isinstance(raw,list) else []):
        try:
            if not isinstance(t,dict): raise ValueError('Invalid trigger')
            tid=str(t.get('id') or '')
            if not re.fullmatch(r'[A-Za-z0-9_]{1,40}',tid) or tid in ids: tid='t'+secrets.token_hex(3)
            kind='event' if t.get('kind')=='event' else 'macro'
            try: delay=min(3600,max(0,int(float(t.get('delay_s') or 0))))
            except (TypeError,ValueError): delay=0
            x={'id':tid,'label':str(t.get('label') or '')[:60],'kind':kind,'macro':'','event':'',
               'position':'end' if t.get('position')=='end' else 'start','device_id':str(t.get('device_id') or ''),
               'action':'off' if t.get('action')=='off' else 'on','delay_s':delay,'enabled':bool(t.get('enabled',True))}
            if kind=='macro':
                m=str(t.get('macro') or '').strip()
                if not MACRO_RE.match(m): raise ValueError('Invalid macro name: '+m[:40])
                x['macro']=m
            else:
                if t.get('event') not in EVENT_IDS: raise ValueError('Invalid event: '+str(t.get('event'))[:40])
                x['event']=t['event']
            if kind=='macro' and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',x['device_id']): raise ValueError('Device id not usable in a macro (letters, digits, _ and - only): '+x['device_id'][:40])
            if x['device_id'] not in known: raise ValueError('Trigger device not found: '+x['device_id'][:40])
            ids.add(tid); out.append(x)
        except ValueError:
            if strict: raise
    return out

def load_triggers(strict=False):
    raw=load(TRIGGERS,{})
    return sanitize_triggers(raw.get('triggers',[]) if isinstance(raw,dict) else [],cfg()['devices'],strict=strict)

def save_triggers(triggers,pending=None):
    old=load(TRIGGERS,{}); old=old if isinstance(old,dict) else {}
    save(TRIGGERS,{'triggers':triggers,'pending_restart':old.get('pending_restart',[]) if pending is None else pending})

def _set_tstate(state,message):
    with TLOCK: TSTATE['state']=state; TSTATE['message']=message; TSTATE['time']=int(time.time())

# ---- Klipper config files through Moonraker's file API (SOC, and SBC when present)
def mr_json(base,path,timeout=6): return json.loads(req(base+path,timeout=timeout).decode() or '{}')

def mr_alive(base):
    try: req(base+'/server/info',timeout=3); return True
    except Exception: return False

def mr_printing(base):
    try: return mr_json(base,'/printer/objects/query?print_stats',4).get('result',{}).get('status',{}).get('print_stats',{}).get('state') in ('printing','paused')
    except Exception: return False

def targets():
    if os.environ.get('OC_MOONRAKER_URL'): return [('TEST',os.environ['OC_MOONRAKER_URL'].rstrip('/'))]
    found=[('SOC','http://127.0.0.1:7125')]
    ip=resolve_sbc_ip()
    if ip: found.append(('SBC','http://%s:7125'%ip))
    return [(n,b) for n,b in found if mr_alive(b)]

def cfg_files(base):
    items=mr_json(base,'/server/files/list?root=config',8).get('result',[])
    return sorted(f['path'] for f in items if str(f.get('path','')).endswith('.cfg') and '.ocpm' not in f['path'] and int(f.get('size') or 0)<600000)

def read_cfg(base,path): return req(base+'/server/files/config/'+urllib.parse.quote(path,safe='/'),timeout=10).decode('utf-8')

def _upload(base,path,data):
    lan_ip(base)
    folder,name=(path.rsplit('/',1)+[''])[:2] if '/' in path else ('',path)
    boundary='----ocpm'+str(int(time.time()*1000)); chunks=[]
    for key,value in (('root','config'),('path',folder)):
        chunks.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'%(boundary,key,value)).encode())
    chunks.append(('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\nContent-Type: application/octet-stream\r\n\r\n'%(boundary,name)).encode()+data+('\r\n--%s--\r\n'%boundary).encode())
    r=urllib.request.Request(base+'/server/files/upload',data=b''.join(chunks),headers={'Content-Type':'multipart/form-data; boundary='+boundary},method='POST')
    urllib.request.urlopen(r,timeout=15).read()

def insert_markers(text,macro,items):
    """Add the marker line(s) to the gcode: block of [gcode_macro macro]. Returns (text, found)."""
    crlf='\r\n' in text; lines=text.split('\n'); eol='\r' if crlf else ''
    head=re.compile(r'\[gcode_macro\s+'+re.escape(macro)+r'\]\s*(?:[#;].*)?',re.I)
    start=next((i for i,l in enumerate(lines) if l[:1]=='[' and head.fullmatch(l.strip())),None)
    if start is None: return text,False
    end=next((j for j in range(start+1,len(lines)) if lines[j][:1]=='['),len(lines))
    g=next((j for j in range(start+1,end) if re.match(r'^gcode\s*:',lines[j])),None)
    if g is None: raise ValueError('Macro %s has no gcode: block'%macro)
    if lines[g].split(':',1)[1].strip(): raise ValueError('Macro %s has G-code on the "gcode:" line itself: move it to the following lines'%macro)
    last=g; indent=None
    for j in range(g+1,end):
        l=lines[j]
        if not l.strip(): continue
        if l[:1] in (' ','\t'): last=j; indent=indent or re.match(r'[ \t]*',l).group(0)
        elif l.startswith(('#',';')): continue
        else: break
    mark=lambda tag:'%s{action_respond_info("OCPM:%s")}%s'%(indent or '    ',tag,eol)
    new=lines[:g+1]+[mark(t) for t,p in sorted(set(items)) if p=='start']+lines[g+1:last+1]+[mark(t) for t,p in sorted(set(items)) if p=='end']+lines[last+1:]
    return '\n'.join(new),True

def restart_klipper(base,wait=70):
    try: req(base+'/printer/restart','POST',{},timeout=8)
    except Exception: pass
    time.sleep(4); end=time.time()+wait
    while time.time()<end:
        try:
            if mr_json(base,'/printer/info',4).get('result',{}).get('state')=='ready': return True
        except Exception: pass
        time.sleep(3)
    return False

def apply_target(label,base,triggers):
    """Make the macros on one Moonraker match the enabled macro triggers (strip + re-insert, idempotent)."""
    desired={}
    for t in triggers:
        if t['kind']=='macro' and t['enabled']: desired.setdefault(t['macro'].lower(),(t['macro'],[]))[1].append(('%s:%s'%(t['device_id'],t['action'].upper()),t['position']))
    changed={}; found=set()
    for path in cfg_files(base):
        old=read_cfg(base,path); new=MARK_RE.sub('',old)
        for key,(macro,items) in desired.items():
            new,hit=insert_markers(new,macro,items)
            if hit: found.add(key)
        if new!=old: changed[path]=(old,new)
    missing=[v[0] for k,v in desired.items() if k not in found]
    out={'label':label,'changed':len(changed),'missing':missing,'restart':None}
    if not changed: return out
    try: ready=mr_json(base,'/printer/info',4).get('result',{}).get('state')=='ready'
    except Exception: ready=False
    for path,(old,new) in changed.items():
        try: req(base+'/server/files/config/'+urllib.parse.quote(path+'.ocpm.bak',safe='/'),timeout=5)
        except Exception: _upload(base,path+'.ocpm.bak',old.encode())
    for path,(old,new) in changed.items(): _upload(base,path,new.encode())
    if mr_printing(base): out['restart']='pending'; return out
    if not ready: out['restart']='later'; return out         # the Klipper not in use: it reads them when it starts
    if restart_klipper(base): out['restart']='ok'; return out
    for path,(old,new) in changed.items(): _upload(base,path,old.encode())     # rollback
    restart_klipper(base); out['restart']='rolled_back'; return out

def describe(results):
    parts=[]
    for r in results:
        if 'error' in r: parts.append('%s: %s'%(r['label'],r['error'])); continue
        s='%s: %s file(s) updated'%(r['label'],r['changed']) if r['changed'] else '%s: up to date'%r['label']
        if r['restart']=='ok': s+=', Klipper restarted'
        elif r['restart']=='pending': s+=', Klipper restart waits for the end of the print'
        elif r['restart']=='later': s+=', read when Klipper starts there'
        elif r['restart']=='rolled_back': s+=', Klipper did not start: change undone'
        if r['missing']: s+=' (macro not found: '+', '.join(r['missing'])+')'
        parts.append(s)
    return '; '.join(parts) if parts else 'No Moonraker reachable'

def apply_triggers(triggers):
    results=[]; pending=[]
    for label,base in targets():
        try:
            r=apply_target(label,base,triggers)
            if r['restart']=='pending': pending.append(label)
        except Exception as exc: r={'label':label,'error':str(exc)}; log('triggers on %s: %s'%(label,exc))
        results.append(r)
    old=load(TRIGGERS,{}); save(TRIGGERS,{'triggers':triggers,'pending_restart':pending})
    return results

def apply_triggers_async(triggers):
    _set_tstate('running','Updating the macros…')
    def work():
        try: res=apply_triggers(triggers); _set_tstate('done',describe(res))
        except Exception as exc: _set_tstate('error',str(exc))
    threading.Thread(target=work,daemon=True).start()

def retry_pending_restart():
    raw=load(TRIGGERS,{}); pend=raw.get('pending_restart') if isinstance(raw,dict) else None
    if not pend: return
    left=[]
    for label,base in targets():
        if label in pend:
            if mr_printing(base): left.append(label); continue
            ok=restart_klipper(base); log('Klipper restart on %s after the print: %s'%(label,'ok' if ok else 'failed'))
    save(TRIGGERS,{'triggers':raw.get('triggers',[]),'pending_restart':left})

def remove_triggers_for_device(device_id):
    raw=load(TRIGGERS,{}); allt=raw.get('triggers',[]) if isinstance(raw,dict) else []
    kept=[t for t in allt if isinstance(t,dict) and t.get('device_id')!=device_id]
    if len(kept)==len(allt): return False
    save_triggers(kept); apply_triggers_async(kept); return True

# ---- reacting
def fire(t):
    def work():
        try:
            if t['delay_s']: time.sleep(t['delay_s'])
            d=next((x for x in cfg()['devices'] if x['id']==t['device_id']),None)
            if not d or not d.get('enabled'): raise RuntimeError('device missing or disabled')
            direct_power(d,t['action']); msg='ok'
        except Exception as exc: msg=str(exc)
        LAST[t['id']]={'time':int(time.time()),'message':msg}
        log('trigger %s (%s %s): %s'%(t['label'] or t['id'],t['device_id'],t['action'],msg))
    threading.Thread(target=work,daemon=True).start()

def derive_events(prev,cur):
    out=[]
    ps,pp=cur.get('print'),prev.get('print')
    if ps and pp and ps!=pp:
        if ps=='printing': out.append('print_resumed' if pp=='paused' else 'print_started')
        elif ps=='paused': out.append('print_paused')
        elif ps in ('complete','cancelled','error'): out.append('print_'+ps)
    if cur.get('homed') and not prev.get('homed'): out.append('homed')
    if cur.get('kerr') and not prev.get('kerr'): out.append('klipper_error')
    if cur.get('idle') and not prev.get('idle'): out.append('idle')
    return out

def trigger_worker():
    seen=set(); primed=False; prev=None
    while not STOP.wait(1.0):
        try:
            active=[t for t in load_triggers() if t['enabled']]
            if not active: primed=False; prev=None; continue
            base=moonraker_base()
            macro_tr={}
            for t in active:
                if t['kind']=='macro': macro_tr.setdefault((t['device_id'],t['action'].upper()),t)
            if macro_tr or not primed:
                store=mr_json(base,'/server/gcode_store?count=80',5).get('result',{}).get('gcode_store',[])
                for e in store:
                    if e.get('type')!='response': continue
                    key=(round(float(e.get('time') or 0),3),str(e.get('message')))
                    if key in seen: continue
                    seen.add(key)
                    m=TAG_RE.search(str(e.get('message')))
                    if primed and m and (m.group(1),m.group(2)) in macro_tr: fire(macro_tr[(m.group(1),m.group(2))])
                if len(seen)>3000: seen.clear()
            events=[t for t in active if t['kind']=='event']
            if events or not primed:
                s=mr_json(base,'/printer/objects/query?print_stats&toolhead&webhooks&idle_timeout',5).get('result',{}).get('status',{})
                cur={'print':(s.get('print_stats') or {}).get('state'),
                     'homed':set('xyz')<=set(str((s.get('toolhead') or {}).get('homed_axes') or '')),
                     'kerr':(s.get('webhooks') or {}).get('state') in ('error','shutdown'),
                     'idle':(s.get('idle_timeout') or {}).get('state')=='Idle'}
                if primed and prev is not None:
                    for ev in derive_events(prev,cur):
                        for t in events:
                            if t['event']==ev: fire(t)
                prev=cur
            primed=True
        except Exception as exc:
            if str(exc)!=getattr(trigger_worker,'last_err',None): log('trigger monitor: '+str(exc))
            trigger_worker.last_err=str(exc)
        else: trigger_worker.last_err=None

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def send(self,code,obj,ctype='application/json'):
        b=(json.dumps(obj) if ctype=='application/json' else obj).encode()
        self.send_response(code); self.send_header('Content-Type',ctype+'; charset=utf-8'); self.send_header('Content-Length',str(len(b)))
        self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(b)
    def device(self,data):
        ident=str(data.get('device_id') or data.get('id') or '')
        for d in cfg()['devices']:
            if d['id']==ident or d['name']==ident: return d
        raise ValueError('Device not found: save it first')
    def inline_device(self,data):
        """A device sent by the page (test / discovery of an unsaved device): secrets merged, never trusted for actions."""
        saved=cfg()['devices']
        raw=data.get('device')
        if isinstance(raw,dict): return merge_secrets(normalize_device(raw,0),saved)
        return self.device(data)
    def origin_ok(self):
        origin=self.headers.get('Origin')
        if not origin: return True
        return urllib.parse.urlsplit(origin).netloc.lower()==(self.headers.get('Host') or '').lower()
    def read_json(self):
        if not self.origin_ok(): raise PermissionError('Cross-origin request refused')
        if (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()!='application/json':
            raise PermissionError('Content-Type must be application/json')
        n=int(self.headers.get('Content-Length','0') or 0)
        if n<0 or n>MAX_BODY: raise ValueError('Invalid request size')
        return json.loads(self.rfile.read(n) or b'{}')
    def do_GET(self):
        path=urllib.parse.urlsplit(self.path).path
        if path=='/': return self.send(200,(ROOT/'web/index.html').read_text(),'text/html')
        if path=='/api/macros':
            try: return self.send(200,{'ok':True,'macros':list_macros(fresh=True)})
            except Exception as exc: return self.send(502,{'ok':False,'error':str(exc)})
        if path=='/api/triggers':
            with TLOCK: st=dict(TSTATE)
            return self.send(200,{'ok':True,'triggers':load_triggers(),'events':[{'id':a,'label':b} for a,b in EVENTS],'status':st,'last':LAST})
        if path=='/api/config':
            c=cfg(); c['devices']=[mask_device(d) for d in c['devices']]; return self.send(200,c)
        if path=='/api/status':
            c=cfg(); primary=c['devices'][0] if c['devices'] else DEFAULT_DEVICE
            return self.send(200,{'version':VERSION,'mode':current_mode(),'soc':soc_status(),'printer':printer_status(primary),'sbc':sbc_status(),
                'devices':[mask_device(d) for d in c['devices']],'energy':load(STATE,{})})
        return self.send(404,{'error':'not found'})
    def do_POST(self):
        try:
            path=urllib.parse.urlsplit(self.path).path
            data=self.read_json(); saved=cfg()['devices']
            if path=='/api/discover':
                return self.send(200,discover_device(self.inline_device(data)))
            if path=='/api/config':
                devices=data.get('devices')
                if not isinstance(devices,list): raise ValueError('devices must be a list')
                normalized=[merge_secrets(normalize_device(d,i),saved) for i,d in enumerate(devices)]
                ids=set(); names=set()
                for d in normalized:
                    if not NAME_RE.match(d['name']): raise ValueError('Invalid power device name: '+d['name'])
                    if d['id'] in ids: raise ValueError('Duplicate device ID: '+d['id'])
                    if d['name'] in names: raise ValueError('Duplicate power device name: '+d['name'])
                    if d['automation_mode'] not in MODES: raise ValueError('Invalid automation mode')
                    for key in ('startup_action','print_start_action','print_finished_action'):
                        if d.get(key) not in ('none','on','off'): raise ValueError('Invalid '+key)
                    for key,val in d['params'].items():
                        if key=='broker' and str(val).strip(): lan_ip('http://'+str(val).strip(),strict=False)
                        if key.endswith('_url') or key in ('address','meter_url'):
                            if str(val).strip(): lan_ip(addr({'address':val}) if key=='address' else str(val),strict=False)
                    ids.add(d['id']); names.add(d['name'])
                save_devices(normalized)
                return self.send(200,{'ok':True,'message':'Device configuration saved.'})
            if path=='/api/triggers':
                new=sanitize_triggers(data.get('triggers'),saved,strict=True)
                if len(new)>50: raise ValueError('Too many triggers')
                save_triggers(new); apply_triggers_async(new)
                return self.send(200,{'ok':True,'message':'Triggers saved, updating the macros…','triggers':new})
            if path=='/api/action':
                return self.send(200,direct_power(self.device(data),data.get('action','')))   # saved device only
            if path=='/api/test':
                return self.send(200,direct_device_status(self.inline_device(data)))
            if path=='/api/delete':
                ident=str(data.get('device_id') or '')
                c=cfg(); kept=[d for d in c['devices'] if d['id']!=ident]
                if len(kept)==len(c['devices']): raise ValueError('Device not found')
                save_devices(kept); gone=remove_triggers_for_device(ident)
                return self.send(200,{'ok':True,'message':'Device deleted.'+(' Its triggers were removed and the macros are being cleaned.' if gone else '')})
            return self.send(404,{'error':'not found'})
        except PermissionError as e: return self.send(403,{'ok':False,'error':str(e)})
        except Exception as e: return self.send(400,{'ok':False,'error':str(e)})

def main():
    if '--apply-kept' in sys.argv: return apply_kept()
    if '--remove-config' in sys.argv:
        return remove_everything()
    if not CFG.exists(): save(CFG,DEFAULT)
    try:
        primary=cfg()['devices'][0] if cfg()['devices'] else DEFAULT_DEVICE
        names=discover_hotends(primary,True)
        print('OpenCreator Power Manager: detected hotends: '+', '.join(names),flush=True)
    except Exception as exc:
        print('OpenCreator Power Manager: hotend discovery failed: '+str(exc),flush=True)
    threading.Thread(target=worker,daemon=True).start()
    threading.Thread(target=trigger_worker,daemon=True).start()
    threading.Thread(target=lambda:[retry_pending_restart() for _ in iter(lambda:STOP.wait(30),True)],daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',PORT),Handler).serve_forever()
if __name__=='__main__': main()
