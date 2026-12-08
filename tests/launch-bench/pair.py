"""Run an offline host/P2 and guest/P1 on two throwaway RetroBat directories."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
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


def launch(root, rom, host, strict, sessions):
    role, slot = ('host', 2) if host else ('client', 1)
    options = {'netplay.nickname':'BenchHost' if host else 'BenchGuest'}
    if host:
        options.update({'netplay.port':'55435','netplay_public_announce':'false'})
    else:
        options.update({'netplayip':'127.0.0.1','netplayport':'55435'})
    station = root/'emulationstation'
    args = [str(station/'emulatorLauncher.exe'),'-system','nes','-emulator','libretro','-core','fceumm','-rom',str(rom)]
    if strict:
        sid = uuid.uuid4().hex
        descriptor = dict(version=1,sessionId=sid,system='nes',rom=str(rom),emulator='libretro',core='fceumm',role=role,
                          ports=[slot],requireProxy=False,options=options)
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions/(sid+'.json')).write_text(json.dumps(descriptor), encoding='utf-8')
        args.extend(['-launchsession', sid])
    else:
        sid = None
        args.extend(['-netplay','true','-netplaymode',role,'-netplay_device_layout','custom_slot','-netplay_custom_slot',str(slot)])
        for key, value in options.items():
            args.extend(['-'+key,value])
    return subprocess.Popen(args,cwd=station), sid


def stop_ra(port):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.sendto(b'QUIT\n',('127.0.0.1',port))


def evidence(root, dest, name):
    logs = list((root/'emulationstation/.emulationstation').glob('*.log'))
    logs += list((root/'emulationstation').glob('*.log'))
    for log in logs:
        try:
            tail = log.read_text(errors='replace')[-60000:]
            (dest/(name+'-'+log.name)).write_text(tail, encoding='utf-8')
            if 'stdout' in log.name:
                print(name, '\n'.join(l for l in tail.splitlines() if re.search('error|fail|Netplay|Driver',l,re.I))[-4000:])
        except OSError:
            pass


def main():
    p=argparse.ArgumentParser()
    p.add_argument('root', type=Path)
    p.add_argument('--launcher-run', type=int)
    args=p.parse_args()
    bench = args.root.resolve()
    result = bench/'evidence'
    result.mkdir(exist_ok=True)
    host, guest = bench/'host',bench/'guest'
    if args.launcher_run:
        artifact=bench/'launcher-build'
        subprocess.run(['gh','run','download',str(args.launcher_run),'--repo','Nelfe80/emulatorlauncher','--name',
            'emulatorLauncher-windows','--dir',str(artifact)],check=True)
        for filename in ['emulatorLauncher.exe','EmulatorLauncher.Common.dll','emulatorLauncher.session-v1.sha256']:
            src=next(artifact.rglob(filename))
            shutil.copy2(src,host/'emulationstation'/filename)
    shutil.copytree(host,guest)
    rom1,rom2 = prepare(host,55481),prepare(guest,55482)
    sessions=Path(os.environ['LOCALAPPDATA'])/'RetroBat/launch-sessions'
    h = g = None
    try:
        h,hid = launch(host,rom1,True,args.launcher_run,sessions)
        host_slot = re.compile(r'\[Netplay\].*?(?:You have joined as player|You have joined with input devices)\s+2\b',re.I)
        guest_slot = re.compile(r'\[Netplay\].*?BenchGuest.*?(?:as player|with input devices)\s+1\b.*?ping:',re.I)
        wait_for(lambda:host_slot.search(read_log(host)), 'host joined P2', [('host',h)], seconds=70)
        assert not guest_slot.search(read_log(host)), 'Guest reported before its launch'
        g,gid = launch(guest,rom2,False,args.launcher_run,sessions)
        wait_for(lambda:guest_slot.search(read_log(host)),'host observed guest on P1',[('host',h),('guest',g)], seconds=70)
        for root,sid,proc in [(host,hid,h),(guest,gid,g)]:
            if sid:
                receipt = json.loads((sessions/(sid+'.started.json')).read_text(encoding='utf-8-sig'))
                assert receipt['launcherPid']==proc.pid and receipt['sessionId']==sid
            assert 'fceumm_libretro' in read_log(root).lower(), f'Core not observed on {root.name}'
        print('Host P2 and Guest P1 confirmed by RetroArch on localhost.')
        stop_ra(55482)
        assert g.wait(timeout=25)==0
        stop_ra(55481)
        assert h.wait(timeout=25)==0
        (result/'outcome.json').write_text(json.dumps({'hostPort':2,'guestPort':1,'core':'fceumm','romSha256':hashlib.sha256(test_cartridge()).hexdigest(),
                     'transport':'strict' if args.launcher_run else 'classic'},indent=2),encoding='utf-8')
    finally:
        for root,proc in [(host,h),(guest,g)]:
            if proc is not None and proc.poll() is None:
                subprocess.run(['taskkill','/pid',str(proc.pid),'/T','/F'],capture_output=True)
            evidence(root,result,root.name)


if __name__=='__main__':
    main()
