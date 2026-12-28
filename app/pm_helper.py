#!/usr/bin/env python3
"""One-shot helper for the native Power Manager core.

The C service does the web UI, the printer monitoring and the automation. Everything that talks to
a device protocol (and the Klipper macro-trigger file editing) is done here, on demand, by the very
same functions as before (power_manager.py), then this process exits.

stdin : {"cmd": ..., ...}     stdout: {"ok": true, "result": ...} | {"ok": false, "error": "..."}
cmds  : status {device} | states {devices}: {id: "on"|"off"|"unknown"}, all at the same time | action {device, action} | discover {device} | meter {device}
        apply-triggers {triggers} | retry-pending
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main():
    real_stdout = sys.stdout
    sys.stdout = sys.stderr          # power_manager.log() prints: keep stdout for the JSON answer only
    try:
        job = json.load(sys.stdin)
        import power_manager as pm
        cmd = job.get('cmd')
        if cmd == 'status':
            out = pm.direct_device_status(job['device'])
        elif cmd == 'states':
            from concurrent.futures import ThreadPoolExecutor

            def state(d):
                try:
                    return d['id'], pm.direct_device_status(d).get('state') or 'unknown'
                except Exception:
                    return d['id'], 'unknown'
            with ThreadPoolExecutor(8) as pool:
                out = dict(pool.map(state, job['devices']))
        elif cmd == 'action':
            out = pm.direct_device_action(job['device'], job['action'])
        elif cmd == 'discover':
            out = pm.discover_device(job['device'])
        elif cmd == 'meter':
            out = {'kwh': pm.meter_kwh(job['device'])}
        elif cmd == 'apply-triggers':
            out = {'message': pm.describe(pm.apply_triggers(job['triggers']))}
        elif cmd == 'retry-pending':
            pm.retry_pending_restart()
            out = {'ok': True}
        else:
            raise ValueError('Unknown helper command')
        answer = {'ok': True, 'result': out}
    except Exception as exc:
        answer = {'ok': False, 'error': str(exc)}
    json.dump(answer, real_stdout)
    real_stdout.flush()


if __name__ == '__main__':
    main()
