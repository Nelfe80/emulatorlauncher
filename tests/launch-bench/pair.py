"""Run an offline host/P2 and guest/P1 on two throwaway RetroBat directories."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET


def test_cartridge():
    # Mapper 0. Each vblank, latch both controllers and sample eight bits each
    # into NES RAM $10/$11. $12 advances once per completed frame.
    code = bytes.fromhex(
        '78 d8 a2 ff 9a a9 00 8d 00 20 8d 01 20 '
        '2c 02 20 10 fb a9 01 8d 16 40 a9 00 8d 16 40 a2 08 '
        'ad 16 40 4a 26 10 ad 17 40 4a 26 11 ca d0 f1 e6 12 4c 0d 80')
    prg = bytearray(16384)
    prg[:len(code)] = code
    prg[-6:] = bytes.fromhex('00 80 00 80 00 80')
    return b'NES\x1a' + bytes([1, 1]) + bytes(10) + prg + bytes(8192)


def wait_for(check, explanation, services=(), seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        for label, service in services:
            if service.poll() is not None:
                raise RuntimeError(f'{label} exited {service.returncode} while waiting for {explanation}')
        time.sleep(.25)
    raise RuntimeError(f'Timed out waiting for {explanation}')


def read_log(root):
    path = root/'emulationstation/.emulationstation/es_launch_stdout.log'
    return path.read_text(errors='replace') if path.exists() else ''


def prepare(root, command_port):
    cfg = root/'emulationstation/.emulationstation/es_settings.cfg'
    tree = ET.parse(cfg)
    settings = tree.getroot()
    def set_setting(key, value):
        node = next((x for x in settings if x.get('name') == key), None)
        if node is None:
            node = ET.SubElement(settings, 'string', name=key)
        node.set('value', value)
    for key, value in {
        'updates.enabled':'0','netplay':'1','retroarch.video_driver':'gdi','retroarch.audio_driver':'null',
        'retroarch.video_fullscreen':'false','retroarch.video_windowed_fullscreen':'false',
        'retroarch.video_windowed_width':'320','retroarch.video_windowed_height':'240',
        'retroarch.input_driver':'dinput','retroarch.input_joypad_driver':'dinput',
        'retroarch.pause_nonactive':'false','retroarch.config_save_on_exit':'false',
        'retroarch.user_language':'0','retroarch.network_cmd_enable':'true','retroarch.network_cmd_port':str(command_port),
        'retroarch.netplay_use_upnp':'false',
    }.items():
        set_setting('global.' + key, value)
    tree.write(cfg, encoding='utf-8', xml_declaration=True)
    rom = root/'roms/nes/Pair.nes'
    rom.parent.mkdir(parents=True, exist_ok=True)
    rom.write_bytes(test_cartridge())
    for folder in ['bios','saves','screenshots','roms']:
        (root/folder).mkdir(exist_ok=True)
    return rom


def launch(root, rom, host, strict, sessions, frontend=None, core='fceumm'):
    role, slot = ('host', 2) if host else ('client', 1)
    options = {'netplay.nickname':'BenchHost' if host else 'BenchGuest'}
    if host:
        options.update({'netplay.port':'55435','netplay_public_announce':'false'})
    else:
        options.update({'netplayip':'127.0.0.1','netplayport':'55435'})
    station = root/'emulationstation'
    args = [str(station/'emulatorLauncher.exe'),'-system','nes','-emulator','libretro','-core','nestopia' if strict else 'fceumm','-rom',str(rom)]
    if strict:
        sid = uuid.uuid4().hex
        descriptor = dict(version=1,sessionId=sid,system='nes',rom=str(rom),emulator='libretro',core=core,role=role,
                          ports=[slot],requireProxy=False,options=options)
        sessions.mkdir(parents=True, exist_ok=True)
        if frontend is None or not frontend.api_dll:
            (sessions/(sid+'.json')).write_text(json.dumps(descriptor), encoding='utf-8')
        if frontend is not None:
            frontend.submit(sid, rom, role)
            return frontend.proc, sid
        args.extend(['-launchsession', sid])
    else:
        sid = None
        args.extend(['-netplay','true','-netplaymode',role,'-netplay_device_layout','custom_slot','-netplay_custom_slot',str(slot)])
        for key, value in options.items():
            args.extend(['-'+key,value])
    return subprocess.Popen(args,cwd=station), sid


def http_json(route, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', 1234, timeout=4)
    try:
        conn.request('GET' if body is None else 'POST', route,
                     None if body is None else json.dumps(body), {'Content-Type': 'application/json'})
        response = conn.getresponse()
        data = response.read()
        assert response.status == (200 if body is None else 202), (route, response.status, data)
        return json.loads(data) if data else {}
    finally:
        conn.close()


class Frontend:
    def __init__(self, root, rom, evidence_dir):
        self.api_dll=os.environ.get('API_PROBE_DLL')
        self.api_proc=None
        self.root=root
        self.evidence_dir=evidence_dir
        station = root/'emulationstation'
        config = station/'.emulationstation'
        # Preserve the shipped NES emulator/core definitions. Only the explicit
        # path and command differ between the two temporary installations.
        systems = ET.parse(config/'es_systems.cfg')
        nes = next(x for x in systems.getroot().findall('system') if x.findtext('name')=='nes')
        for other in list(systems.getroot()):
            if other is not nes:
                systems.getroot().remove(other)
        nes.find('path').text = rom.parent.as_posix()
        nes.find('command').text = ('"%HOME%/emulatorLauncher.exe" '
            '-system %SYSTEM% -emulator libretro -core nestopia -rom %ROM% %CONTROLLERSCONFIG%')
        systems.write(config/'es_systems.cfg',encoding='utf-8',xml_declaration=True)
        games=ET.Element('gameList')
        game=ET.SubElement(games,'game')
        ET.SubElement(game,'path').text='./'+rom.name
        ET.SubElement(game,'name').text='Pair'
        ET.ElementTree(games).write(rom.parent/'gamelist.xml',encoding='utf-8',xml_declaration=True)
        cfg=config/'es_settings.cfg'
        tree=ET.parse(cfg)
        for typ,name,value in [('bool','ExternalFrontendApi','true'),('bool','StartupOnGameList','true'),
                           ('bool','audio.bgmusic','false'),('bool','CheckBiosesAtLaunch','false'),('bool','PublicWebAccess','false'),('int','ScreenSaverTime','0'),
                           ('string','StartupSystem','nes'),('string','GamelistViewStyle','basic'),
                           ('string','TransitionStyle','instant')]:
            for existing in list(tree.getroot()):
                if existing.get('name')==name: tree.getroot().remove(existing)
            ET.SubElement(tree.getroot(),typ,name=name,value=value)
        tree.write(cfg,encoding='utf-8',xml_declaration=True)
        self.proc=subprocess.Popen([str(station/'emulationstation.exe'),'--home',str(station),
            '--windowed','--resolution','640','480','--gamelist-only','--no-splash'],cwd=station,env={**os.environ,'GALLIUM_DRIVER':'llvmpipe'})
        self.body=None

    def submit(self, sid, rom, role):
        def selected():
            try:
                journal=http_json('/events')
            except (ConnectionError, TimeoutError):
                return False
            pick=journal.get('state',{}).get('selection') or {}
            args=pick.get('args',[])
            ready=(journal.get('state',{}).get('availability') or {}).get('event')=='frontend-ready'
            if ready and len(args)==5 and args[0]=='gamelist' and args[3]=='nes' and Path(args[4])==rom:
                return journal['epoch'],args[4],journal['latest']
        epoch,path,self.after=wait_for(selected,'ES stable NES selection',[('ES',self.proc)],seconds=55)
        caps=http_json('/caps')
        assert caps.get('LaunchSession')==1 and caps.get('Events')==2, caps
        self.body=dict(sessionId=sid,epoch=epoch,system='nes',path=path)
        self.submit_once('epoch-changed', dict(self.body,epoch='1'))
        self.submit_once('selection-changed',dict(self.body,path=path+'.other.nes'))
        if self.api_dll:
            self.api_proc=subprocess.Popen(['dotnet',self.api_dll,str(self.root),str(rom),sid,str(self.evidence_dir),role],
                                           cwd=self.root,creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            self.submit_once('')

    def events(self):
        page=http_json(f"/events?epoch={self.body['epoch']}&after={self.after}")
        assert not page['reset'] and page['epoch']==self.body['epoch'], page
        return page['events']

    def submit_once(self, expected, payload=None):
        request=http_json('/launch-session',payload or self.body)['requestId']
        def completed():
            rows=self.events()
            row=next((x for x in rows if x['event']=='command-result' and x['args'][:3]==
                      [str(request),'launch-session',self.body['sessionId']]),None)
            if row: assert row['args'][3]==expected,(row,expected)
            return row
        wait_for(completed,'ES launch command result',[('ES',self.proc)])

    def restored(self, result):
        rows=self.events()
        start=next(x for x in rows if x['event']=='game-launching' and x['args'][-1]==self.body['sessionId'])
        def read_restored():
            ev=self.events()
            return ev if any(x['event']=='frontend-restored' and x['args'][0]==str(start['sequence']) for x in ev) else None
        ev=wait_for(read_restored,'ES restored after host exit',[('ES',self.proc)],seconds=40)
        assert any(x['event']=='game-process-exited' and x['args'][0]==str(start['sequence']) and x['args'][-1]=='0' for x in ev)
        accepted=[x for x in ev if x['event']=='command-result' and len(x['args'])==4
                  and x['args'][1:]==['launch-session',self.body['sessionId'],'']]
        assert len(accepted)==1, accepted
        self.submit_once('session-consumed')
        assert sum(x['event']=='game-launching' and x['args'][-1]==self.body['sessionId'] for x in self.events())==1
        (result/'frontend-events.json').write_text(json.dumps(ev,indent=2),encoding='utf-8')


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def solo(root, rom, port):
    station=root/'emulationstation'
    old=station/'.emulationstation/es_launch_stdout.log'
    old.unlink(missing_ok=True)
    proc=subprocess.Popen([str(station/'emulatorLauncher.exe'),'-system','nes','-emulator','libretro',
        '-core','nestopia','-rom',str(rom)],cwd=station)
    try:
        wait_for(lambda: 'nestopia_libretro' in read_log(root).lower(),'solo reopened with Nestopia',[('solo',proc)])
        assert 'You have joined as player' not in read_log(root)
        # Loading the core precedes RetroArch's UDP command listener. Wait for
        # real running content before asking it to quit.
        def playing():
            with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
                sock.settimeout(.4)
                sock.sendto(b'GET_STATUS\n',('127.0.0.1',port))
                try:
                    return b'PLAYING' in sock.recvfrom(2048)[0]
                except (TimeoutError, ConnectionError):
                    return False
        wait_for(playing,'RetroArch reports playing in solo',[('solo',proc)],seconds=30)
        stop_ra(port)
        assert proc.wait(timeout=25)==0
    finally:
        if proc.poll() is None:
            subprocess.run(['taskkill','/pid',str(proc.pid),'/T','/F'],capture_output=True)


def stop_ra(port):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.sendto(b'QUIT\n',('127.0.0.1',port))


def evidence(root, dest, name):
    logs = list((root/'emulationstation/.emulationstation').glob('*.log'))
    logs += list((root/'emulationstation').glob('*.log'))
    logs += list((root/'emulationstation/.emulationstation').glob('es_log.txt'))
    for log in logs:
        try:
            tail = log.read_text(errors='replace')[-60000:]
            (dest/(name+'-'+log.name)).write_text(tail, encoding='utf-8')
            if 'stdout' in log.name or log.name=='es_log.txt':
                print(name, '\n'.join(l for l in tail.splitlines() if re.search('error|fail|Netplay|Driver',l,re.I))[-4000:])
        except OSError:
            pass


def get_build(repo, run, name, dest):
    deadline=time.monotonic()+720
    while time.monotonic()<deadline:
        info=subprocess.check_output(['gh','run','view',str(run),'--repo',repo,'--json','status,conclusion'],text=True)
        state=json.loads(info)
        if state['status']=='completed':
            assert state['conclusion']=='success', (repo,run,state)
            subprocess.run(['gh','run','download',str(run),'--repo',repo,'--name',name,'--dir',str(dest)],check=True)
            return
        time.sleep(15)
    raise RuntimeError(f'{repo} build {run} has not completed')


def main():
    p=argparse.ArgumentParser()
    p.add_argument('root', type=Path)
    p.add_argument('--launcher-run', type=int)
    p.add_argument('--es-run', type=int)
    args=p.parse_args()
    bench = args.root.resolve()
    result = bench/'evidence'
    result.mkdir(exist_ok=True)
    host, guest = bench/'host',bench/'guest'
    if args.launcher_run:
        artifact=bench/'launcher-build'
        get_build('Nelfe80/emulatorlauncher',args.launcher_run,'emulatorLauncher-windows',artifact)
        for filename in ['emulatorLauncher.exe','EmulatorLauncher.Common.dll','emulatorLauncher.session-v1.sha256']:
            src=next(artifact.rglob(filename))
            shutil.copy2(src,host/'emulationstation'/filename)
    shutil.copytree(host,guest)
    rom1,rom2 = prepare(host,55481),prepare(guest,55482)
    sessions=Path(os.environ['LOCALAPPDATA'])/'RetroBat/launch-sessions'
    frontend=None
    frontend_root=guest if os.environ.get('FRONTEND_ROLE')=='client' else host
    if args.es_run:
        artifact=bench/'frontend-build'
        get_build('Nelfe80/emulationstation',args.es_run,'EmulationStation-native-frontend-integration-Windows-x64',artifact)
        exe=next(artifact.rglob('emulationstation.exe'))
        assert next(artifact.rglob('SHA256SUMS.txt')).read_text(encoding='utf-8-sig').split()[0]==fingerprint(exe)
        shutil.copy2(exe,frontend_root/'emulationstation/emulationstation.exe')
    settings=[root/'emulators/retroarch/retroarch.cfg' for root in (host,guest)]
    original=[fingerprint(path) for path in settings]
    h = g = None
    try:
        if args.es_run and frontend_root==host:
            frontend=Frontend(host,rom1,result)
        h,hid = launch(host,rom1,True,args.launcher_run,sessions,frontend=frontend)
        host_slot = re.compile(r'\[Netplay\].*?(?:You have joined as player|You have joined with input devices)\s+2\b',re.I)
        guest_slot = re.compile(r'\[Netplay\].*?BenchGuest.*?(?:as player|with input devices)\s+1\b.*?ping:',re.I)
        services=[('host',h)]
        if frontend and frontend.api_proc:
            services.append(('API production transport',frontend.api_proc))
        wait_for(lambda:host_slot.search(read_log(host)), 'host joined P2', services, seconds=70)
        assert not guest_slot.search(read_log(host)), 'Guest reported before its launch'
        if args.es_run and frontend_root==guest:
            frontend=Frontend(guest,rom2,result)
        g,gid = launch(guest,rom2,False,args.launcher_run,sessions,frontend if frontend_root==guest else None)
        wait_for(lambda:guest_slot.search(read_log(host)),'host observed guest on P1',[('host',h),('guest',g)], seconds=70)
        for root,sid,proc in [(host,hid,h),(guest,gid,g)]:
            if sid:
                receipt = json.loads((sessions/(sid+'.started.json')).read_text(encoding='utf-8-sig'))
                assert receipt['sessionId']==sid and receipt['core']=='fceumm'
                assert receipt['role']==('host' if root==host else 'client') and receipt['ports']==([2] if root==host else [1])
                if frontend is None or root!=frontend_root:
                    assert receipt['launcherPid']==proc.pid
                assert fingerprint(root/'emulators/retroarch'/('.launch-'+sid+'.cfg'))
            assert 'fceumm_libretro' in read_log(root).lower(), f'Core not observed on {root.name}'
        print('Host P2 and Guest P1 confirmed by RetroArch on localhost.')
        stop_ra(55482)
        if frontend and frontend_root==guest:
            frontend.restored(result)
        else:
            assert g.wait(timeout=25)==0
        stop_ra(55481)
        if frontend and frontend_root==host:
            frontend.restored(result)
        else:
            assert h.wait(timeout=25)==0
        if args.launcher_run:
            for root,sid in [(host,hid),(guest,gid)]:
                report=json.loads((sessions/(sid+'.finished.json')).read_text(encoding='utf-8-sig'))
                assert report['sessionId']==sid and report['exitCode']==0
                assert not (root/'emulators/retroarch'/('.launch-'+sid+'.cfg')).exists()
            assert original == [fingerprint(path) for path in settings], 'Shared RetroArch config changed'
            if frontend and frontend.api_proc:
                (result/'allow-api-cleanup').touch()
                assert frontend.api_proc.wait(timeout=35)==0
                assert (result/'api-success.json').exists()
            # Preserve the successful two-instance logs before reusing the guest installation.
            evidence(guest,result,'guest-netplay')
            fail,fid=launch(guest,rom2,False,True,sessions,core='benchmissingcore')
            assert fail.wait(timeout=30)!=0, 'Missing core was substituted'
            failed=json.loads((sessions/(fid+'.finished.json')).read_text(encoding='utf-8-sig'))
            assert failed['exitCode']!=0 and not (sessions/(fid+'.started.json')).exists()
            assert original == [fingerprint(path) for path in settings]
            solo(guest,rom2,55482)
            print('Strict host/guest config isolation, missing core rejection, and classic solo with Nestopia confirmed.')
        (result/'outcome.json').write_text(json.dumps({'hostPort':2,'guestPort':1,'core':'fceumm','romSha256':hashlib.sha256(test_cartridge()).hexdigest(),
                     'transport':('api-es' if frontend and frontend.api_dll else 'es' if frontend else 'launcher' if args.launcher_run else 'classic')},indent=2),encoding='utf-8')
    finally:
        if frontend and frontend.api_proc and frontend.api_proc.poll() is None:
            frontend.api_proc.terminate()
        for root,proc in [(host,h),(guest,g)]:
            if frontend and root==frontend_root:
                proc=frontend.proc
            if proc is not None and proc.poll() is None:
                subprocess.run(['taskkill','/pid',str(proc.pid),'/T','/F'],capture_output=True)
            evidence(root,result,root.name)


if __name__=='__main__':
    main()
