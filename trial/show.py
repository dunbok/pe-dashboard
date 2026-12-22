import json
c=json.load(open('data/etf_calc.json'));from src import etf
f=json.load(open('trial/foreign.json'))
print(c['ref_date'])
for t,x in c['funds'].items():
    m=x['metrics'];k=etf.metric_cells(m,1)
    e=lambda a,b:round((1+a)/b,1) if a is not None and b else None
    print(t,'tr',x['trailing_pe'],x['mean_5y'],x['median_5y'],'fwd',x['forward_pe'],x['fwd'].get('mean_5y'),x['fwd'].get('median_5y'),x['fwd'].get('since'),'|EV',e(m.get('nd'),m.get('ebitda')),'Y',e(m.get('y_nd'),m.get('y_ebitda')),{a:b for a,b in k.items() if b is not None},{a[6:]:b for a,b in m.items() if a.startswith('cover')},m['left_out'])
print({t:(v.get('Price/Earnings') if isinstance(v,dict) else v) for t,v in f['yahoo_fund'].items()})
