"""Read-only Python tools. No LLM or Agent loop is involved in stage 1."""
from pathlib import Path
from datetime import date
from contextlib import contextmanager
import re
import sqlite3
from .seed_data import SNAPSHOT_DATE
from .access import (allowed_person, current_scope, forbidden_payload, record_denial,
                     source_owners)
import os

DEFAULT_DB = Path(os.environ.get('ARCHIVE_DB_PATH', Path(__file__).resolve().parents[2]/'archive_data'/'archive_demo.db'))

@contextmanager
def _connect(db_path):
    # mode=ro also prevents silently creating a missing database.
    con = sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()

def _date(value):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):
        raise ValueError('日期必须是 YYYY-MM-DD 格式。')
    date.fromisoformat(value)
    return value

def _person_id(value):
    if not isinstance(value,str) or not re.fullmatch(r'P\d{3}',value):
        raise ValueError('人员编号必须是 P 加三位数字。')
    return value

def _error(message):
    return {'status':'invalid_argument','data':[],'message':str(message)}

def find_person(name, birth_date=None, *, db_path=DEFAULT_DB):
    """Exact name/former-name search; never silently choose a same-name person."""
    if not isinstance(name,str) or not name.strip():
        return _error('姓名不能为空。')
    try:
        if birth_date is not None:_date(birth_date)
    except ValueError as exc:return _error(exc)
    sql='SELECT person_id,name,birth_date,former_name FROM persons WHERE (name=? OR former_name=?)'
    params=[name.strip(),name.strip()]
    if birth_date is not None:
        sql+=' AND birth_date=?';params.append(birth_date)
    sql+=' ORDER BY person_id'
    with _connect(db_path) as con:
        rows=[dict(r) for r in con.execute(sql,params)]
    scope=current_scope()
    denied=[row['person_id'] for row in rows if not allowed_person(row['person_id'],scope)]
    if denied:
        record_denial('find_person','person',denied)
        rows=[row for row in rows if allowed_person(row['person_id'],scope)]
    status='ok' if len(rows)==1 else ('needs_clarification' if rows else 'not_found')
    result={'status':status,'data':rows,'message':'有多名候选，请补充身份条件。' if len(rows)>1 else ''}
    if denied:
        result['denied_person_ids']=denied
        result['message']=(result['message']+' ' if result['message'] else '')+'部分候选不在你的访问范围内。'
    return result

def query_events(person_id,event_type=None,as_of=None,*,db_path=DEFAULT_DB):
    """Latest known revisions, filtered by effective time; NOT knowledge-as-of reconstruction."""
    try:
        _person_id(person_id)
        if event_type is not None and event_type not in ('education','employment'):
            raise ValueError('事件类型只支持 education 或 employment。')
        if as_of is not None:
            _date(as_of)
            if as_of>SNAPSHOT_DATE:raise ValueError('本教学快照不支持预测快照日之后的事实。')
    except (ValueError,TypeError) as exc:return _error(exc)
    if not allowed_person(person_id,current_scope()):
        record_denial('query_events','person',[person_id])
        return forbidden_payload('该人员档案')
    sql='SELECT e.* FROM events e WHERE e.person_id=? AND e.is_latest=1'
    params=[person_id]
    if event_type is not None:sql+=' AND e.event_type=?';params.append(event_type)
    if as_of is not None:
        # Unknown ends remain candidates, but are explicitly marked uncertain.
        sql+=' AND e.valid_from<=? AND (e.valid_to>? OR e.end_status IN (\'ongoing\',\'unknown\'))'
        params.extend([as_of,as_of])
    sql+=' ORDER BY e.valid_from,e.event_id'
    with _connect(db_path) as con:
        if con.execute('SELECT 1 FROM persons WHERE person_id=?',(person_id,)).fetchone() is None:
            return {'status':'person_not_found','data':[],'snapshot_date':SNAPSHOT_DATE}
        rows=[dict(r) for r in con.execute(sql,params)]
    warnings=[]
    for row in rows:
        row['temporal_certainty']='uncertain_end' if row['end_status']=='unknown' else 'supported_interval'
        row['evidence_status']='available' if row['source_id'] else 'missing'
        if row['end_status']=='unknown':warnings.append('存在结束时间未知的记录，不能据此确认查询日仍在任职。')
        if not row['source_id']:warnings.append('最新修改没有关联证明，应核对修改日志和原始材料；不能推断主观意图。')
    status='needs_verification' if warnings else ('ok' if rows else 'no_matching_record')
    return {'status':status,'data':rows,'as_of':as_of,'snapshot_date':SNAPSHOT_DATE,
            'warnings':list(dict.fromkeys(warnings)),
            'message':'未找到匹配记录，不代表当时没有上学或工作。' if not rows else ''}

def get_change_log(person_id,event_id=None,*,db_path=DEFAULT_DB):
    try:
        _person_id(person_id)
        if event_id is not None and (not isinstance(event_id,str) or not re.fullmatch(r'E\d{3}',event_id)):
            raise ValueError('事件编号必须是 E 加三位数字。')
    except ValueError as exc:return _error(exc)
    if not allowed_person(person_id,current_scope()):
        record_denial('get_change_log','person',[person_id])
        return forbidden_payload('该人员的变更记录')
    sql='''SELECT r.*,old.organization AS old_organization,new.organization AS new_organization,
           old.valid_from AS old_valid_from,new.valid_from AS new_valid_from,
           old.valid_to AS old_valid_to,new.valid_to AS new_valid_to
           FROM revisions r JOIN events old ON old.version_id=r.old_version_id
           JOIN events new ON new.version_id=r.new_version_id
           WHERE new.person_id=?'''
    params=[person_id]
    if event_id is not None:sql+=' AND r.event_id=?';params.append(event_id)
    sql+=' ORDER BY r.changed_at,r.change_id'
    with _connect(db_path) as con:
        if con.execute('SELECT 1 FROM persons WHERE person_id=?',(person_id,)).fetchone() is None:
            return {'status':'person_not_found','data':[]}
        rows=[dict(r) for r in con.execute(sql,params)]
    return {'status':'ok' if rows else 'no_changes','data':rows}

def get_evidence(source_ids,*,db_path=DEFAULT_DB):
    if not isinstance(source_ids,list) or not source_ids or len(source_ids)>20:
        return _error('source_ids 必须是包含 1～20 个来源编号的列表。')
    if any(not isinstance(x,str) or not re.fullmatch(r'S\d{3}',x) for x in source_ids):
        return _error('来源编号必须是 S 加三位数字。')
    unique=list(dict.fromkeys(source_ids))
    placeholders=','.join('?' for _ in unique)
    scope=current_scope()
    with _connect(db_path) as con:
        rows=[dict(r) for r in con.execute('SELECT * FROM sources WHERE source_id IN ('+placeholders+') ORDER BY source_id',unique)]
        owners=source_owners(con,unique) if scope.mode!='unrestricted' else {}
    denied=[]
    if scope.mode!='unrestricted':
        kept=[]
        for row in rows:
            person_ids=owners.get(row['source_id']) or set()
            if person_ids and all(allowed_person(pid,scope) for pid in person_ids):
                kept.append(row)
            else:
                denied.append(row['source_id'])
        rows=kept
    found={r['source_id'] for r in rows}
    missing=[x for x in unique if x not in found and x not in denied]
    if denied:
        record_denial('get_evidence','source',denied)
    if denied and not rows:
        result=forbidden_payload('这些来源')
        result['denied_source_ids']=denied
        result['missing_source_ids']=missing
        return result
    result={'status':'partial' if missing and rows else ('not_found' if missing else 'ok'),
            'data':rows,'missing_source_ids':missing}
    if denied:
        result['denied_source_ids']=denied
        result['status']='partial'
    return result
