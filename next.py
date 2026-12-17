"""Validate backlog and list ready tasks. Python standard library only."""
import json,sys
from pathlib import Path
from graphlib import TopologicalSorter
root=Path(__file__).resolve().parent
rows=json.loads((root/'tasks.json').read_text())
tasks={r['id']:r for r in rows}
if len(tasks)!=len(rows): raise ValueError('Duplicate IDs')
graph={k:r['requires'] for k,r in tasks.items()}
unknown={p for deps in graph.values() for p in deps}-tasks.keys()
if unknown: raise ValueError(unknown)
order=list(TopologicalSorter(graph).static_order())
state=json.loads((root/'progress.json').read_text())
if state.keys()-tasks.keys(): raise ValueError('Unknown progress ID')
for k,v in state.items():
    if v['status'] not in ('claimed','blocked','review','site_pending','done') or not v.get('note') or not v.get('owner'):
        raise ValueError('Missing owner, status or note for '+k)
    if v['status']=='done' and not v.get('evidence'): raise ValueError('Missing evidence '+k)
done={k for k,v in state.items() if v['status']=='done'}
for k in done:
    if set(graph[k])-done: raise ValueError('Incomplete dependency for '+k)
focus=set()
def include(k):
    if k in focus: return
    focus.add(k)
    for p in graph[k]: include(p)
for k in sys.argv[1:] or order: include(k)
print(len(tasks),'tasks validated;',len(done),'complete;',len(focus-done),'remaining in selection')
for k in order:
    if k in focus-done and set(graph[k])<=done:
        print(k,state.get(k,{}).get('status','READY'),tasks[k]['owner'],tasks[k]['work'])
