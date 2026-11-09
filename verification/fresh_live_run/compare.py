import json, sys
def load(p): return json.load(open(p))
def summary(s):
    ents = {e['id']: (e['kind'], e['display_name']) for e in s['entities'].values()}
    accts = {a['id']: (a['account_number'], a.get('parent_id'), tuple((b['value'], b['kind'], b.get('as_of')) for b in a['balances'])) for a in s['accounts'].values()}
    rels = {(r['subject_id'], r['predicate'], r['object_id'], r.get('standing'), r.get('certainty'), r.get('status')) for r in s['relationships'].values()}
    qs = {(q['kind'], q['severity'], q['status'], q['question'][:110]) for q in s['questions'].values()}
    conf = {c['id'] if 'id' in c else str(i): (c.get('attribute'), c.get('status')) for i, c in enumerate(s.get('conflicts', {}).values() if isinstance(s.get('conflicts'), dict) else s.get('conflicts', []))}
    docs = {d['file_name']: (tuple(d.get('statement_identifiers', [])), tuple(u['value'] for u in d.get('unresolved_identifiers', []))) for d in s['documents'].values()}
    return dict(entities=ents, accounts=accts, relationships=rels, questions=qs, conflicts=conf, documents=docs, derived_balances=s.get('derived', {}).get('balances', {}))
def diff(a, b, name):
    if isinstance(a, dict) and name != 'derived_balances':
        ka, kb = set(a), set(b)
        for k in sorted(ka - kb, key=str): print(f"  - committed only: {k} {a[k]}")
        for k in sorted(kb - ka, key=str): print(f"  + fresh only:     {k} {b[k]}")
        for k in sorted(ka & kb, key=str):
            if a[k] != b[k]: print(f"  ~ {k}: committed={a[k]} fresh={b[k]}")
    elif isinstance(a, set):
        for k in sorted(a - b, key=str): print(f"  - committed only: {k}")
        for k in sorted(b - a, key=str): print(f"  + fresh only:     {k}")
    else:
        ta = {k: (v['total'], v['as_of_dates'], sorted(v['accounts'])) for k, v in a.get('by_attribution', {}).items()}
        tb = {k: (v['total'], v['as_of_dates'], sorted(v['accounts'])) for k, v in b.get('by_attribution', {}).items()}
        print(f"  sum_of_leaf_accounts committed={a.get('sum_of_leaf_accounts')} fresh={b.get('sum_of_leaf_accounts')}")
        for k in sorted(set(ta) | set(tb)):
            print(("  = " if ta.get(k) == tb.get(k) else "  ~ ") + f"{k}: committed={ta.get(k)} fresh={tb.get(k)}")
for n in (1, 2, 3):
    c, f = summary(load(sys.argv[1] + f"/state_after_batch_{n}.json")), summary(load(sys.argv[2] + f"/state_after_batch_{n}.json"))
    print(f"\n######## batch {n}: counts committed/fresh: " + ", ".join(f"{k}={len(c[k])}/{len(f[k])}" for k in c if k != 'derived_balances'))
    for k in c:
        print(f"## {k}")
        diff(c[k], f[k], k)
