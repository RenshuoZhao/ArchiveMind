"""Build a new learning database; never overwrite an existing file."""
from pathlib import Path
import argparse
import json
import sqlite3
import sys
from .seed_data import PERSONS, SNAPSHOT_DATE, make_rows

ROOT = Path(__file__).resolve().parent

def build(output):
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents accidental overwrite, including a race.
    try:
        with output.open('xb'):
            pass
    except FileExistsError:
        raise SystemExit(f'文件已存在，不会覆盖：{output}\n请使用 --output 指定一个新的数据库文件。')
    sources, events, revisions = make_rows()
    with sqlite3.connect(output) as con:
        con.executescript((ROOT/'schema.sql').read_text(encoding='utf-8'))
        con.execute('PRAGMA foreign_keys = ON')
        con.executemany('INSERT INTO persons VALUES (?, ?, ?, ?)', PERSONS)
        con.executemany('INSERT INTO sources VALUES (?, ?, ?, ?)', sources)
        con.executemany('INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', events)
        con.executemany('INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)', revisions)
        assert con.execute('PRAGMA foreign_key_check').fetchall() == []
        assert con.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        counts = {'persons':con.execute('SELECT COUNT(*) FROM persons').fetchone()[0],
                  'logical_events':con.execute('SELECT COUNT(DISTINCT event_id) FROM events').fetchone()[0],
                  'event_versions':con.execute('SELECT COUNT(*) FROM events').fetchone()[0],
                  'latest_versions':con.execute('SELECT COUNT(*) FROM events WHERE is_latest=1').fetchone()[0],
                  'revisions':con.execute('SELECT COUNT(*) FROM revisions').fetchone()[0],
                  'sources':con.execute('SELECT COUNT(*) FROM sources').fetchone()[0]}
    return {'database':str(output),'snapshot_date':SNAPSHOT_DATE,'counts':counts}

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--output', type=Path, default=ROOT.parents[1]/'archive_data'/'archive_demo.db')
    args = ap.parse_args()
    print(json.dumps(build(args.output),ensure_ascii=False,indent=2))
