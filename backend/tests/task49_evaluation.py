"""Read-only local regression: fixed source-image labels, no API or DB writes."""
import hashlib
import json
import socket
from collections import Counter,defaultdict
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from app.ocr_runtime import extract_document
from tests.task42_baseline import outcome

def measure():
    root=Path(__file__).parents[2]
    truth=json.loads(Path(__file__).with_name('task49_ground_truth.json').read_text('utf-8'))
    files={hashlib.sha256(p.read_bytes()).hexdigest():p for p in (root/'backend/uploads').glob('*.png')}
    scores={side:defaultdict(Counter) for side in ('before','after')}
    times=[]
    with patch.object(socket.socket,'connect',side_effect=RuntimeError('Network disabled for image regression')):
        for case in truth:
            if case['sha256'] not in files:
                print('BLOCKED_SOURCE',case['source_invoice_id'],flush=True);continue
            started=perf_counter()
            result=extract_document(files[case['sha256']].read_bytes(),'png',allow_llm=False)
            elapsed=perf_counter()-started;times.append(elapsed)
            after={**result.fields,'items':result.items}
            adjustments=result.metadata.get('financial_context',{}).get('observations',[])
            discounts={v['value'] for v in adjustments if v.get('role')=='discount' and v.get('value') is not None}
            after['discount_amount']=next(iter(discounts)) if len(discounts)==1 else None
            for side,actual in (('before',case['before']),('after',after)):
                for key,expected in case['expected'].items():
                    if key=='items':continue
                    scores[side][key][outcome(expected,actual.get(key),key)]+=1
                for index,item in enumerate(case['expected']['items']):
                    rows=actual.get('items') or []
                    for key,value in item.items():
                        scores[side]['item.'+key][outcome(value,rows[index].get(key) if index<len(rows) else None,key)]+=1
            print('DOCUMENT',json.dumps({'id':case['source_invoice_id'],'seconds':round(elapsed,2),'after':after,
                'numeric_conflicts':result.metadata.get('numeric_evidence_conflicts'),
                'llm':result.metadata.get('llm')},default=str,ensure_ascii=False),flush=True)
    print('TOTAL',json.dumps({'scores':scores,'mean_seconds':sum(times)/len(times) if times else None,
        'documents':len(times),'split':'development; no independent held-out'},default=str,ensure_ascii=False),flush=True)

if __name__=='__main__':measure()
