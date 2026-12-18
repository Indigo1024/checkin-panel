#!/usr/bin/env python3
"""一致性全量快照 + 加密备份载体（restic 或 storage.to 中转）。

设计要点：
  - 备份期间必须停面板，否则 SQLite/Chromium profile 可能拷到写了一半的状态；
  - 与签到 API / CLI / VNC 启动共用同一把 flock 锁，拿锁后停面板；
  - 残留的 .maintenance 标记只能视为中断遗留并清掉；
  - SQLite 用在线 backup API 导出后切 journal_mode=DELETE 并删 -wal/-shm，
    以 immutable=1 打开做 PRAGMA integrity_check；
  - 每分钟/每小时探测，满 interval_seconds 才真干活。
"""
from __future__ import annotations
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time


def _on_terminate(signum, frame):
    # Raising SystemExit (not os._exit) lets in-flight finally blocks run, so an
    # interrupted backup still clears the maintenance flag and restarts the panel.
    raise SystemExit('terminated by signal %d' % signum)


for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    try:
        signal.signal(_sig, _on_terminate)
    except (ValueError, OSError):
        pass


def is_due(last_success, now, interval=259200):
    return last_success is None or now-float(last_success)>=interval


def sha256_file(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def build_manifest(root):
    root=Path(root)
    return {str(p.relative_to(root)):sha256_file(p) for p in sorted(root.rglob('*')) if p.is_file() and not p.is_symlink() and p.name!='MANIFEST.json'}


def verify_manifest(root,manifest):
    root=Path(root)
    return [name for name,digest in manifest.items() if not (root/name).is_file() or (root/name).is_symlink() or sha256_file(root/name)!=digest]


def restic(cfg,args):
    env=os.environ.copy()
    env.update(RESTIC_REPOSITORY=cfg['repository'],RESTIC_PASSWORD_FILE=cfg['password_file'],GOMAXPROCS='2')
    cmd=[cfg.get('restic','/usr/local/bin/restic')]
    if cfg['repository'].startswith('sftp:'):
        base=Path(cfg['password_file']).parent
        host=cfg.get('sftp_host','<backup-host>')
        ssh=f'ssh -i {base}/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={base}/known_hosts checkin-backup@{host} -s sftp'
        cmd+=['-o','sftp.command='+ssh]
    return subprocess.run(cmd+list(args),env=env,text=True,capture_output=True,check=True,timeout=10800)


def copy_tree(source,target):
    target=Path(target);target.parent.mkdir(parents=True,exist_ok=True)
    if Path(source).is_dir():
        target.mkdir(exist_ok=True)
        subprocess.run(['rsync','-a','--delete','--exclude=__pycache__','--exclude=*.pyc','--exclude=.maintenance','--exclude=.checkin-operation.lock','--exclude=.profile-locks','--exclude=logs','--exclude=venv',str(source)+'/',str(target)+'/'],check=True)
    else:shutil.copy2(source,target)


def run_backup(cfg,force=False):
    os.umask(0o077)
    stage=Path(cfg['stage']);state_file=Path(cfg.get('state_file','/var/lib/checkin-backup/state.json'))
    state_file.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    # Prevent overlapping timer/manual backup invocations before inspecting state.
    with (state_file.parent/'backup.lock').open('a+') as guard:
        try:
            fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'already_running','lock':str(state_file.parent/'backup.lock')}
        prior=json.loads(state_file.read_text()) if state_file.exists() else {}
        if not force and not is_due(prior.get('last_success'),time.time(),cfg.get('interval_seconds',259200)):
            return {'status':'not_due','last_success':prior['last_success']}
        root=Path(cfg.get('root','/'));manage=cfg.get('manage_service',True);service=cfg.get('service','checkin-panel')
        docker=cfg.get('docker','docker')
        data=root/'opt/checkin/app/data';data.mkdir(parents=True,exist_ok=True)
        stage.mkdir(mode=0o700,parents=True,exist_ok=True)
        # Snapshot staging must reflect THIS run only; keep the image archive cache.
        shutil.rmtree(stage/'rootfs',ignore_errors=True)
        (stage/'MANIFEST.json').unlink(missing_ok=True)
        paths=cfg.get('paths',['opt/checkin/app','opt/checkin/ops','opt/checkin/infra','opt/vnc-browser','etc/cloudflared.env'])
        if manage:
            unit_dir=root/'etc/systemd/system'
            if unit_dir.is_dir():
                paths+=['etc/systemd/system/'+p.name for p in unit_dir.iterdir() if p.name.startswith(('vnc-','checkin-','cloudflared'))]
            running=subprocess.check_output([docker,'ps','--format','{{.Names}}'],text=True).splitlines()
            if any(x.startswith('vnc-chrome') for x in running):raise RuntimeError('VNC is open; backup deferred to protect login activity')
        if cfg.get('save_image',True):
            images=stage/'images';images.mkdir(exist_ok=True)
            image_id=subprocess.check_output([docker,'image','inspect',cfg.get('image','checkin-panel:local'),'--format','{{.Id}}'],text=True).strip()
            marker=images/'image-id';archive=images/'checkin-panel.tar'
            if archive.exists() and marker.exists() and marker.read_text()==image_id:
                pass  # cached archive still matches the running image
            else:
                subprocess.run([docker,'save','-o',str(archive)+'.partial',cfg.get('image','checkin-panel:local')],check=True)
                Path(str(archive)+'.partial').replace(archive);marker.write_text(image_id)
            (stage/'binaries').mkdir(exist_ok=True)
            for name in cfg.get('binaries',['cloudflared','restic']):
                src=next((c for c in (f'/usr/bin/{name}',f'/usr/local/bin/{name}',f'/usr/sbin/{name}') if Path(c).is_file()),None)
                if src:copy_tree(src,stage/('binaries/'+name))
                else:(stage/('binaries/'+name+'.not-found')).write_text('binary absent on host at backup time\n')
        maintenance=data/'.maintenance'
        with (data/'.checkin-operation.lock').open('a+') as op_lock:
            # The same inode is used by API/CLI/VNC start; wait for in-flight checkins.
            fcntl.flock(op_lock,fcntl.LOCK_EX)
            # Holding this lock proves no check-in can be in flight, so any flag we
            # find was left behind by an interrupted run and must be cleared, not
            # trusted -- otherwise one killed backup keeps the panel down for days.
            stale=maintenance.exists()
            if stale:
                print('clearing stale maintenance flag left by an interrupted backup',flush=True)
                maintenance.unlink()
            maintenance.write_text('consistent backup\n')
            was_running=False
            try:
                if manage:
                    was_running=subprocess.check_output([docker,'inspect','-f','{{.State.Running}}',service],text=True).strip()=='true'
                    if was_running:subprocess.run([docker,'stop','-t','90',service],check=True)
                for name in paths:
                    p=root/name
                    if p.exists():copy_tree(p,stage/'rootfs'/name)
                profiles=stage/'rootfs/opt/checkin/app/data/browser_profiles'
                if profiles.exists():
                    for entry in profiles.rglob('*'):
                        if entry.name in ('SingletonLock','SingletonCookie','SingletonSocket') and entry.is_symlink():
                            entry.unlink()
                db=stage/'rootfs/opt/checkin/app/data/checkin.db'
                normalized=db.with_name('checkin.normalized.db')
                with sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True) as src:
                    with sqlite3.connect(normalized) as dst:
                        src.backup(dst)
                        dst.execute('PRAGMA journal_mode=DELETE')
                db.unlink()
                for suffix in ('-wal','-shm'):
                    Path(str(db)+suffix).unlink(missing_ok=True)
                normalized.replace(db)
                with sqlite3.connect('file:'+str(db)+'?mode=ro&immutable=1',uri=True) as c:
                    assert c.execute('pragma integrity_check').fetchone()[0]=='ok','SQLite integrity failed'
                    account_count=c.execute('select count(*) from accounts').fetchone()[0]
                required=cfg.get('required_paths',['opt/checkin/app/data/checkin.db','opt/checkin/app/.env','etc/cloudflared.env','opt/checkin/infra/cloudflare.json','opt/vnc-browser/panel.env'])
                for name in required:
                    if not (stage/'rootfs'/name).is_file():raise RuntimeError('Missing backup prerequisite: '+name)
            finally:
                maintenance.unlink(missing_ok=True)
                # A stale flag means the previous run stopped the panel and died before
                # restarting it, so a not-running panel cannot be trusted as deliberate:
                # restore it. A panel we never touched is left exactly as found.
                if was_running or (stale and manage):
                    subprocess.run([docker,'start',service],check=True)
                    if subprocess.check_output([docker,'inspect','-f','{{.State.Running}}',service],text=True).strip()!='true':
                        raise RuntimeError('panel failed to restart after backup; service left down')
        manifest={'created_at':dt.datetime.now(dt.timezone.utc).isoformat(),'account_count':account_count,'files':build_manifest(stage)}
        (stage/'MANIFEST.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
        if cfg.get('snapshot_only'):
            return {'status':'snapshot_ready','account_count':account_count}
        result=restic(cfg,['backup',str(stage),'--host',cfg.get('host','checkin-panel'),'--tag',cfg.get('tag','full'),'--json'])
        summaries=[json.loads(l) for l in result.stdout.splitlines() if l.startswith('{')]
        summary=next(x for x in summaries if x.get('message_type')=='summary')
        snapshot=summary['snapshot_id']
        # Read back exact snapshot before pruning the dedicated repository.
        restored=json.loads(restic(cfg,['snapshots',snapshot,'--json']).stdout)
        assert len(restored)==1 and restored[0]['id'].startswith(snapshot)
        restic(cfg,['check'])
        restic(cfg,['forget','--keep-last',str(cfg.get('keep_last',3)),'--group-by','host,tags','--host',cfg.get('host','checkin-panel'),'--tag',cfg.get('tag','full'),'--prune'])
        snapshots=json.loads(restic(cfg,['snapshots','--json','--host',cfg.get('host','checkin-panel'),'--tag',cfg.get('tag','full')]).stdout)
        assert len(snapshots)<=cfg.get('keep_last',3)
        state={'status':'success','last_success':time.time(),'snapshot_id':snapshot,'account_count':account_count,'retained':len(snapshots),'files':len(manifest['files']),'processed_bytes':summary.get('total_bytes_processed')}
        tmp=state_file.with_suffix('.tmp');tmp.write_text(json.dumps(state,indent=2));tmp.replace(state_file)
        return state


def restore_backup(cfg,target,snapshot='latest'):
    """Restore a snapshot and verify it before declaring success."""
    target=Path(target)
    if target.exists() and any(target.iterdir()):
        raise ValueError('restore target exists and is not empty: '+str(target))
    target.mkdir(mode=0o700,parents=True,exist_ok=True)
    restic(cfg,['restore',snapshot,'--target',str(target)])
    manifests=sorted(target.rglob('MANIFEST.json'))
    if len(manifests)!=1:raise RuntimeError('expected exactly one manifest, found %d'%len(manifests))
    manifest=json.loads(manifests[0].read_text());stage=manifests[0].parent
    drift=verify_manifest(stage,manifest['files'])
    if drift:raise RuntimeError('restored files failed verification: '+', '.join(drift[:10]))
    db=stage/'rootfs/opt/checkin/app/data/checkin.db'
    with sqlite3.connect(db) as c:
        integrity=c.execute('pragma integrity_check').fetchone()[0]
        if integrity!='ok':raise RuntimeError('restored SQLite failed integrity check: '+integrity)
        count=c.execute('select count(*) from accounts').fetchone()[0]
    if count!=manifest['account_count']:
        raise RuntimeError('account count mismatch: restored %d vs manifest %d'%(count,manifest['account_count']))
    return {'status':'verified','path':str(stage),'snapshot':snapshot,'account_count':count,
            'files':len(manifest['files']),'created_at':manifest['created_at']}


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',default='/etc/checkin-backup/config.json');p.add_argument('--force',action='store_true')
    p.add_argument('--restore',metavar='TARGET',help='restore + verify a snapshot into TARGET');p.add_argument('--snapshot',default='latest')
    args=p.parse_args();cfg=json.loads(Path(args.config).read_text())
    out=restore_backup(cfg,args.restore,args.snapshot) if args.restore else run_backup(cfg,args.force)
    print(json.dumps(out,ensure_ascii=False),flush=True)

if __name__=='__main__':main()
