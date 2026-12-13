"""Repair one verified private conversation; dry-run unless --apply is given."""
import argparse
import json
import sqlite3
import time
import urllib.request

USER_CONFIG = {
    'database': r'C:\Users\admin\AppData\Local\AI-SCRM\multi-account\instances\local-1\scrm-18081\customer_service.db',
    'api': 'http://127.0.0.1:18160/api/Client/ExecCommand',
    'client': 2,
    'self_id': '1688857821845826',
    'peer_id': '1688857958860194',
    'apply': False,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key, value in USER_CONFIG.items():
        parser.add_argument('--' + key.replace('_', '-'), default=value,
                            **({'action': 'store_true'} if isinstance(value, bool) else {'type': type(value)}))
    args = parser.parse_args()
    def query(kind, data):
        request = urllib.request.Request(args.api, data=json.dumps({
            'type': kind, 'client': args.client, 'getData': True, 'data': data
        }).encode(), headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.load(response)
        if isinstance(result, str):
            result = json.loads(result)
        assert result['code'] == 200, 'Weiling lookup failed'
        return result['data']
    assert str(query(11035, {})['user_id']) == args.self_id, 'Client identity changed'
    peer = query(11039, {'user_id': args.peer_id})
    conversation = 'S:' + args.self_id + '_' + args.peer_id
    assert str(peer['user_id']) == args.peer_id
    assert peer['conversation_id'] == conversation
    name = peer.get('remark') or peer.get('username') or args.peer_id
    with sqlite3.connect(args.database) as conn:
        before = conn.execute('SELECT display_name FROM conversations WHERE conversation_id=?', (conversation,)).fetchone()
        assert before, 'Conversation missing'
        if args.apply:
            backup = args.database + '.before-peer-repair-' + str(time.time_ns()) + '.bak'
            with sqlite3.connect(backup) as target:
                conn.backup(target)
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('UPDATE conversations SET display_name=? WHERE conversation_id=?', (name, conversation))
            changed = conn.execute("UPDATE messages SET direction='out' WHERE conversation_id=? AND sender_id=? AND receiver_id=? AND direction='in'", (conversation, args.self_id, args.peer_id)).rowcount
            conn.commit()
            print(json.dumps({'backup': backup, 'directions_corrected': changed}, ensure_ascii=False))
        print(json.dumps({'before': before[0], 'peer_name': name, 'applied': args.apply}, ensure_ascii=False))


if __name__ == '__main__':
    main()
