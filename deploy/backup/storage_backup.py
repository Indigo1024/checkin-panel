#!/usr/bin/env python3
"""加密离线归档备份（storage.to 中转 + 校验机回执）——可选加固路线。

流程：
  1. 先调用 backup_snapshot.py 生成一致性快照（拿签到锁、短暂停止面板、
     复制 data/ 与 .env 等，并导出 DELETE journal 的 SQLite 副本 + MANIFEST）；
  2. 把快照目录直接管道进 openssl 加密（AES-256-CBC / PBKDF2 iter 200000），
     磁盘上不产生明文包，写成 `<prefix>-YYYYmmddTHHMMSS.tar.gz.enc`；
  3. 算 SHA256，经中转上传拿到文件 id；
  4. 把 id / sha256 / 文件名 / 解密口令发给校验机（SSH stdin JSON），
     校验机下载→解密→逐文件 manifest→SQLite integrity→账号数校验后才回
     `status=verified`、并带上它核对到的 sha256；
  5. 本地比对 sha256 一致才写状态文件、删中转副本和本地 .enc。
     任一步失败写 storage-error.json，等下一轮重试。

环境要求：
  - `/etc/checkin-backup/config.json`：仓库密码文件路径 password_file、
    interval_seconds（默认 259200 秒 = 72 小时）、可选 archive_prefix。
  - `/etc/checkin-backup/storage_ssh` + `storage_known_hosts`：到校验机的 SSH 密钥。
  - `/opt/sto-bridge/stobridge.py`：中转站上传/删除客户端。
  - 校验机地址由 `CHECKIN_BACKUP_VERIFY_HOST` 指定（ssh 目标，如 user@host）。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import time

BASE = pathlib.Path('/var/lib/checkin-backup')
STATE = BASE / 'storage-state.json'
CONFIG = pathlib.Path('/etc/checkin-backup/config.json')
SNAPSHOT_MODULE = '/opt/checkin/ops/backup_snapshot.py'
STORAGE_CLIENT = '/opt/sto-bridge/stobridge.py'


def command(args, **kw):
    r = subprocess.run(args, capture_output=True, timeout=7200, **kw)
    if r.returncode:
        raise RuntimeError((r.stderr or b'').decode(errors='replace')[-3000:])
    return r


def verify_host() -> str:
    host = os.getenv('CHECKIN_BACKUP_VERIFY_HOST', '').strip()
    if not host:
        raise RuntimeError('CHECKIN_BACKUP_VERIFY_HOST is not set')
    return host


def main(force: bool = False) -> None:
    os.umask(0o077)
    with (BASE / 'storage-route.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('already_running')
            return
        cfg = json.loads(CONFIG.read_text())
        prior = json.loads(STATE.read_text()) if STATE.exists() else {}
        if not force and time.time() - prior.get('last_success', 0) < cfg.get('interval_seconds', 259200):
            print('not_due')
            return
        try:
            # 1. consistent snapshot (holds the check-in lock, stops panel briefly)
            spec = importlib.util.spec_from_file_location('snapshot', SNAPSHOT_MODULE)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cfg['state_file'] = str(BASE / 'snapshot-state.json')
            cfg['snapshot_only'] = True
            mod.run_backup(cfg, True)

            prefix = cfg.get('archive_prefix', 'panel')
            stamp = time.strftime('%Y%m%dT%H%M%S', time.gmtime())
            name = f'{prefix}-{stamp}.tar.gz.enc'
            enc = BASE / name

            # 2. compress | encrypt in one pipe; never stage an unencrypted tarball
            tar = subprocess.Popen(
                ['tar', '-C', str(BASE), '-czf', '-', 'stage'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            r = subprocess.run(
                ['openssl', 'enc', '-aes-256-cbc', '-salt', '-pbkdf2', '-iter', '200000',
                 '-pass', 'file:' + cfg['password_file'], '-out', str(enc)],
                stdin=tar.stdout, capture_output=True, timeout=1800)
            tar.stdout.close()
            tar.wait()
            assert r.returncode == 0 and tar.returncode == 0, 'archive encryption failed'

            # 3. sha256 + upload via relay
            hasher = hashlib.sha256()
            with enc.open('rb') as source:
                for block in iter(lambda: source.read(4 * 1024 * 1024), b''):
                    hasher.update(block)
            digest = hasher.hexdigest()
            for attempt in range(2):
                try:
                    uploaded = command(['python3', STORAGE_CLIENT, 'up', str(enc), '--days', '1'])
                    break
                except Exception:
                    if attempt:
                        raise
                    time.sleep(15)
            text = uploaded.stdout.decode()
            ids = re.findall(r'https://storage.to/([A-Za-z0-9]+)', text)
            assert ids, 'upload did not return id'
            ident = ids[-1]

            # 4. ask the verifier to download/decrypt/verify, then check its sha256
            req = {'id': ident, 'sha256': digest, 'name': name,
                   'password': pathlib.Path(cfg['password_file']).read_text().strip()}
            ssh = ['ssh', '-i', '/etc/checkin-backup/storage_ssh',
                   '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                   '-o', 'UserKnownHostsFile=/etc/checkin-backup/storage_known_hosts',
                   verify_host()]
            verified = None
            for attempt in range(2):
                try:
                    verified = json.loads(command(ssh, input=json.dumps(req).encode()).stdout)
                    break
                except Exception:
                    if attempt:
                        raise
                    time.sleep(15)
            assert verified['status'] == 'verified' and verified['sha256'] == digest

            # 5. only now record success; drop relay copy and local archive
            verified.update(last_success=time.time(), transport='storage.to')
            tmp = STATE.with_suffix('.tmp')
            tmp.write_text(json.dumps(verified, indent=2))
            tmp.replace(STATE)
            subprocess.run(['python3', STORAGE_CLIENT, 'rm', ident],
                           capture_output=True, timeout=60)
            enc.unlink()
            (BASE / 'storage-error.json').unlink(missing_ok=True)
            print(json.dumps(verified), flush=True)
        except Exception as e:
            (BASE / 'storage-error.json').write_text(
                json.dumps({'failed_at': time.time(), 'error': str(e)}))
            raise


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--force', action='store_true')
    main(p.parse_args().force)
