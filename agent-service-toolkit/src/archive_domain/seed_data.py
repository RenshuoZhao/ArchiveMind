"""Entirely fictional learning fixtures. No real personal or court records."""

SNAPSHOT_DATE = '2026-10-28'

PERSONS = [
    ('P001', '林舟', '1998-04-12', '林小舟'),
    ('P002', '林舟', '1996-11-03', None),
    ('P003', '周宁', '1999-06-08', '周安'),
    ('P004', '许言', '2001-03-09', None),
    ('P005', '陈禾', '1997-09-20', None),
    ('P006', '余清', '1995-12-01', None),
    ('P007', '唐予', '1998-08-17', None),
    ('P008', '黎安', '2000-01-22', None),
    ('P009', '顾川', '1994-05-30', None),
    ('P010', '沈禾', '1996-10-06', None),
]

# Three logical events per person: education, first job, later job.
# These tuples describe the documentary facts, before the deliberately
# unsupported edit to P010's later job.
EXPERIENCES = [
    ('澄川学院','2016-09-01','2020-07-01','青石研究所','2020-07-01','2024-03-01','松林技术中心','2024-03-01','ongoing'),
    ('星河学院','2014-09-01','2018-07-01','远帆档案馆','2018-07-01','2022-08-01','云杉数据站','2022-08-01','ongoing'),
    ('明湾学院','2017-09-01','2021-07-01','映川事务所','2021-07-01','2023-06-01','北辰文献中心','2023-06-01','ongoing'),
    ('望舒学院','2019-09-01','2023-07-01','云岚资料室','2023-07-01','2024-01-01','雨桐文献馆','2025-01-01','ongoing'),
    ('秋水学院','2015-09-01','2019-07-01','秋原服务站','2019-07-01','2022-07-01','湖岚资料馆','2022-07-01','unknown'),
    ('白榆学院','2013-09-01','2017-07-01','晨汐档案室','2017-07-01','2021-04-01','杉影研究所','2021-04-01','ongoing'),
    ('远汀学院','2016-09-01','2020-07-01','星渡资料馆','2020-07-01','2023-01-01','听澜档案所','2023-01-01','ongoing'),
    ('清湾学院','2018-09-01','2022-07-01','雾川事务所','2022-07-01','2024-09-01','夏栖技术站','2024-09-01','ongoing'),
    ('南栀学院','2012-09-01','2016-07-01','知远工作室','2016-07-01','2020-05-01','溪林文献馆','2020-05-01','ongoing'),
    ('泊川学院','2014-09-01','2018-07-01','汀岚资料站','2018-07-01','2023-02-01','月桥档案中心','2023-02-01','ongoing'),
]

def make_rows():
    """Return 30 sources, 40 event versions, and 10 revision records."""
    sources, events, revisions = [], [], []
    # P001 corrects its first job; everyone else revises the later job.
    revised_slots = {1: 1, **{i: 2 for i in range(2, 11)}}
    for person_no, person in enumerate(PERSONS, 1):
        pid, name, _, _ = person
        ed, ed_from, ed_to, first, first_from, first_to, later, later_from, later_status = EXPERIENCES[person_no-1]
        facts = [('education',ed,ed_from,ed_to,'ended'),
                 ('employment',first,first_from,first_to,'ended'),
                 ('employment',later,later_from,None,later_status)]
        for slot, (kind, org, start, end, status) in enumerate(facts):
            num = (person_no-1)*3 + slot+1
            eid, sid = f'E{num:03}', f'S{num:03}'
            # The fictional archive was initially imported in 2025; effective
            # dates can be much earlier than this database recording time.
            recorded = '2025-01-15T09:00:00'
            if pid == 'P003' and slot == 2:
                recorded = '2025-03-15T09:00:00'
            ending = ('至'+end+'（不含结束日）') if end else ('未登记结束，教学快照标记为持续' if status=='ongoing' else '结束时间未知')
            issued = '2025-03-15' if pid=='P003' and slot==2 else '2025-01-10'
            sources.append((sid, f'{pid} {kind} 虚构证明', issued,
                            f'纯虚构教学材料：{pid}（{name}），{start}起在{org}，{ending}。'))
            if slot == revised_slots[person_no]:
                old_org = '青石研究院' if eid=='E002' else org+'（旧录误字）'
                new_org, new_source = org, sid
                reason = '核对虚构证明后修正单位名称录入错误。'
                changed = f'2025-02-{9+person_no:02}T10:00:00'
                if pid == 'P003':
                    changed = '2025-03-16T10:00:00'
                    reason = '2025年补录2023年的经历后，次日核对证明修正名称。'
                if pid == 'P010':
                    old_org, new_org, new_source = org, '赤羽数据所', None
                    reason = '批量更新；未附新的证明或审批依据，修改意图无法确定。'
                old_end = '2024-06-01' if eid=='E002' else end
                events.append((eid+'V1',eid,pid,kind,old_org,start,old_end,status,recorded,1,0,sid))
                events.append((eid+'V2',eid,pid,kind,new_org,start,end,status,changed,2,1,new_source))
                revisions.append((f'R{person_no:03}',eid,eid+'V1',eid+'V2',changed,
                                  f'虚构录入员{person_no:02}',reason,new_source))
            else:
                events.append((eid+'V1',eid,pid,kind,org,start,end,status,recorded,1,1,sid))
    return sources, events, revisions
