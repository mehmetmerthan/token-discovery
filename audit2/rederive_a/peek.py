import json, sys, collections
path = sys.argv[1]
n = 0
routes = collections.Counter()
gas = collections.Counter()
lat = collections.Counter()
mn = collections.Counter()
kcs = collections.Counter()
books = collections.Counter()
sides = collections.Counter()
tmin = 1e18; tmax = 0
with open(path, 'r', encoding='utf-8') as fh:
    for line in fh:
        n += 1
        if n % 50000: 
            pass
        r = json.loads(line)
        routes[r['route']] += 1
        if 'gas_usd' in r: gas[(r['token'], r['gas_usd'])] += 1
        if 'latency_s' in r: lat[(r['token'], r['latency_s'])] += 1
        if 'max_notional_usd' in r: mn[(r['token'], r['max_notional_usd'])] += 1
        if 'kcs_discount' in r: kcs[r['kcs_discount']] += 1
        books[(r['token'], 'bids' in r)] += 1
        sides[(r['token'], r['side'])] += 1
        tmin = min(tmin, r['t']); tmax = max(tmax, r['t'])
print('rows', n, 'tmin', tmin, 'tmax', tmax, 'hours', (tmax - tmin) / 3600)
for k, v in sorted(routes.items()): print('route', k, v)
for k, v in sorted(gas.items()): print('gas', k, v)
for k, v in sorted(lat.items()): print('lat', k, v)
for k, v in sorted(mn.items(), key=str): print('maxn', k, v)
print('kcs', dict(kcs))
for k, v in sorted(books.items()): print('book', k, v)
for k, v in sorted(sides.items()): print('side', k, v)
