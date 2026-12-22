import json
f=json.load(open('trial/foreign.json'));I=f['infos']
def n(x):
    try: return float(x)
    except: return None
for t,x in f['funds'].items():
    tot=x['equity'];tr=fw=ct=cf=e=nd=ce=v0=0;bad=[]
    for name,isin,y,v in x['rows']:
        i=I.get(y) or {}
        m=n(i.get('move')); 
        v=v*(m or 1); v0+=v
        cap=n(i.get('marketCap'));fx=n(i.get('cap_fx'));ni=n(i.get('netIncomeToCommon'));p=n(i.get('regularMarketPrice'));fe=n(i.get('forwardEps'))
        if cap and fx and ni is not None: tr+=v*ni/(cap*fx);ct+=v
        else: bad.append((name,y,round(v/tot,3)))
        fp=n(i.get('forwardPE'))
        if fp: cf+=v; fw+=v/fp
        db,ca,eb=(n(i.get(k)) for k in('totalDebt','totalCash','ebitda'))
        if cap and fx and None not in(db,ca,eb): ce+=v;e+=v*eb/(cap*fx);nd+=v*(db-ca)/(cap*fx)
    print(t,x['date'],'value now/then',round(v0/tot,2),'PE',ct/tr,'cov',ct/v0,'fwd',cf/fw,cf/v0,'EV',(ce+nd)/e,ce/v0,'missing',bad[:6])
    for name,isin,y,v in x['rows'][:12]:
        i=I.get(y) or {}; print('  ',name[:28],isin,y,round(v/tot*100,1),{k:i.get(k) for k in('currency','financialCurrency','marketCap','netIncomeToCommon','trailingPE','forwardPE','cap_fx','move')})
