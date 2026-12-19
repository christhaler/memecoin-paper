#!/usr/bin/env python3
"""Solana paper simulator. No wallet, signer, or order/transaction submission."""
import argparse, hmac, json, os, re, sqlite3, sys, time
from contextlib import contextmanager
from decimal import Decimal as D, InvalidOperation, ROUND_DOWN
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

B58 = r"[1-9A-HJ-NP-Za-km-z]"
ADDRESS = re.compile(B58 + "{32,44}\\Z")
SIGNATURE = re.compile(B58 + "{64,90}\\Z")
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
QUOTE_ASSETS = {WSOL, USDC}
DB_DEFAULT = "data/paper.sqlite3"
LANES = ("scout", "copy")
BODY_MAX = 1_048_576
FEE = D("0.001")
HEDGE = D("0.005")  # adverse simulation haircut on top of provided quote, not predicted market impact
MAX_ENTRY_CENTS = 1000

def ok_addr(val):
    return isinstance(val, str) and ADDRESS.fullmatch(val) is not None

def now_s():
    return int(time.time())

def num(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a number")
    try:
        x = D(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("missing or invalid numeric field") from None
    if not x.is_finite() or abs(x) > D("100000000000000000000"):
        raise ValueError("invalid numeric range")
    return x

@contextmanager
def db(path):
    conn = sqlite3.connect(path, timeout=0.35, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def initialize(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with db(path) as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS accounts(lane TEXT PRIMARY KEY, cash INTEGER NOT NULL CHECK(cash>=0));
        INSERT OR IGNORE INTO accounts VALUES ('scout',10000),('copy',10000);
        CREATE TABLE IF NOT EXISTS signal(
          id TEXT PRIMARY KEY, lane TEXT NOT NULL, mint TEXT NOT NULL, side TEXT NOT NULL,
          observed INTEGER NOT NULL, opened INTEGER NOT NULL, source TEXT NOT NULL, state TEXT DEFAULT 'pending'
        );
        CREATE TABLE IF NOT EXISTS positions(
          lane TEXT NOT NULL, mint TEXT NOT NULL, basis INTEGER NOT NULL, quantity TEXT NOT NULL,
          entry_price TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(lane,mint)
        );
        CREATE TABLE IF NOT EXISTS fills(
          event TEXT PRIMARY KEY, lane TEXT NOT NULL, mint TEXT NOT NULL, side TEXT NOT NULL,
          usd_cents INTEGER NOT NULL, price TEXT NOT NULL, quantity TEXT NOT NULL, created INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS receipts(signature TEXT PRIMARY KEY, observed INTEGER NOT NULL);
        """)

def add_scout(path, mint, source, stamp=None):
    if not ok_addr(mint) or mint in QUOTE_ASSETS or not isinstance(source,str) or not (1 <= len(source) <= 256):
        raise ValueError("provide a valid mint and short accountable lead source")
    stamp = now_s() if stamp is None else stamp
    sid = "scout:" + mint + ":" + str(stamp)
    with db(path) as c:
        c.execute("INSERT OR IGNORE INTO signal(id,lane,mint,side,observed,opened,source) VALUES(?,?,?,?,?,?,?)",
                  (sid,"scout",mint,"buy",stamp,stamp,source))
    return sid

def swap_leg(doc, watch):
    # Recognize simple, attributable, quote-asset-to-token swaps only.
    if not isinstance(doc,dict) or doc.get("type")!="SWAP" or doc.get("transactionError") is not None:
        return None
    payer = doc.get("feePayer")
    if not ok_addr(payer) or payer not in watch:
        return None
    ev = doc.get("events")
    sw = ev.get("swap") if isinstance(ev,dict) else None
    if not isinstance(sw,dict):
        return None
    buckets = []
    for token_key,native_key in (("tokenInputs","nativeInput"),("tokenOutputs","nativeOutput")):
        toks = sw.get(token_key,[])
        if not isinstance(toks,list) or len(toks)>12:
            return None
        found = set()
        for t in toks:
            if not isinstance(t,dict) or t.get("userAccount") != payer or not ok_addr(t.get("mint")):
                return None
            try:
                raw = t.get("rawTokenAmount")
                if not isinstance(raw,dict) or num(raw.get("tokenAmount"))<=0:
                    return None
            except ValueError:
                return None
            found.add(t["mint"])
        nat = sw.get(native_key)
        if nat:
            if not isinstance(nat,dict) or nat.get("account")!=payer:
                return None
            try:
                if num(nat.get("amount"))<=0:
                    return None
            except ValueError:
                return None
            found.add(WSOL)
        if len(found)!=1:
            return None
        buckets.append(next(iter(found)))
    before, after = buckets
    if before in QUOTE_ASSETS and after not in QUOTE_ASSETS:
        return after,"buy",payer
    if after in QUOTE_ASSETS and before not in QUOTE_ASSETS:
        return before,"sell",payer
    return None

def ingest(path, payload, watch, stamp=None):
    stamp = now_s() if stamp is None else stamp
    if not isinstance(payload,list) or not 1<=len(payload)<=256:
        raise ValueError("expected an enhanced webhook batch of 1–256 records")
    queued = 0
    with db(path) as c:
        c.execute("BEGIN IMMEDIATE")
        for doc in payload:
            if not isinstance(doc,dict):
                continue
            sig, seen = doc.get("signature"), doc.get("timestamp")
            if not isinstance(sig,str) or not SIGNATURE.fullmatch(sig) or type(seen) is not int:
                continue
            if not stamp-900<=seen<=stamp+20:
                continue
            leg = swap_leg(doc, watch)
            if not leg:
                continue
            if not c.execute("INSERT OR IGNORE INTO receipts VALUES(?,?)",(sig,stamp)).rowcount:
                continue
            mint, side, wallet = leg
            queued += c.execute("INSERT INTO signal(id,lane,mint,side,observed,opened,source) VALUES(?,?,?,?,?,?,?)",
                                ("helius:"+sig,"copy",mint,side,seen,stamp,wallet)).rowcount
        c.commit()
    return queued

def check_quote(q, mint, stamp, buy):
    if not isinstance(q,dict) or q.get("mint")!=mint or not ok_addr(q.get("pair")):
        raise ValueError("mint/pool verification missing")
    age = stamp - num(q.get("quote_at"))
    if not 0 <= age <= 30:
        raise ValueError("quote missing freshness or too old")
    if q.get("route_ok") is not True:
        raise ValueError("no verified execution route")
    bid, ask = num(q.get("bid_usd")), num(q.get("ask_usd"))
    if not (0 < bid <= ask and (ask-bid)/ask <= D("0.04")):
        raise ValueError("non-executable two-way quote or spread > 4%")
    impact = num(q.get("impact_fraction"))
    if not 0 <= impact <= D("0.01"):
        raise ValueError("price impact > 1% or missing")
    if buy:
        pool_age = stamp - num(q.get("pool_created_at"))
        if pool_age < 72*3600:
            raise ValueError("pool younger than 72 hours")
        if num(q.get("liquidity_usd"))<100000 or num(q.get("volume_h24_usd"))<100000:
            raise ValueError("liquidity or reported 24-hour volume below $100k")
        buys, sells = num(q.get("buys_h24")),num(q.get("sells_h24"))
        if buys<0 or sells<25 or buys+sells<100 or buys%1 or sells%1:
            raise ValueError("insufficient two-sided recent activity")
        if q.get("mint_authority_disabled") is not True or q.get("freeze_authority_disabled") is not True:
            raise ValueError("mint/freeze authority active or unverified")
        if q.get("standard_spl_verified") is not True:
            raise ValueError("token program or special token restrictions unverified")
        largest, top_ten = num(q.get("largest_holder_fraction")),num(q.get("top_ten_holder_fraction"))
        if not 0 <= largest <= D("0.10") or not largest <= top_ten <= D("0.35"):
            raise ValueError("holder concentration too high or unknown")
        if q.get("liquidity_controls_reviewed") is not True:
            raise ValueError("pool liquidity control not reviewed")
    return bid, ask

def whole_cents(x):
    return int((x*100).to_integral_value(rounding=ROUND_DOWN))

def process(path, sid, q, stamp=None):
    stamp = now_s() if stamp is None else stamp
    with db(path) as c:
        c.execute("BEGIN IMMEDIATE")
        event = c.execute("SELECT * FROM signal WHERE id=?",(sid,)).fetchone()
        if event is None:
            raise ValueError("unknown signal")
        if event["state"]!="pending":
            raise ValueError("already processed or expired")
        lane,mint,side = event["lane"],event["mint"],event["side"]
        if stamp < event["opened"]+60:
            raise ValueError("60-second post-receipt observation required")
        if stamp > event["observed"]+900:
            c.execute("UPDATE signal SET state='expired' WHERE id=?",(sid,))
            c.commit()
            raise ValueError("signal expired; no simulated fill")
        b,a = check_quote(q,mint,stamp,side=="buy")
        pos = c.execute("SELECT * FROM positions WHERE lane=? AND mint=?",(lane,mint)).fetchone()
        if side=="buy":
            if pos or c.execute("SELECT COUNT(*) FROM positions").fetchone()[0]>=3:
                raise ValueError("existing position or three-position cap")
            cash = c.execute("SELECT cash FROM accounts WHERE lane=?",(lane,)).fetchone()[0]
            cents = min(cash,MAX_ENTRY_CENTS)
            if cents<100:
                raise ValueError("insufficient virtual funds")
            if num(q.get("buy_notional_usd")) < D(cents)/100 or num(q.get("sell_notional_usd")) < D(cents)/100:
                raise ValueError("verified bilateral quote does not cover the position")
            price = a*(1+HEDGE)
            quantity = D(cents)/100/(price*(1+FEE))
            c.execute("UPDATE accounts SET cash=cash-? WHERE lane=?",(cents,lane))
            c.execute("INSERT INTO positions VALUES(?,?,?,?,?,?)",(lane,mint,cents,str(quantity),str(price),sid))
        else:
            if not pos:
                raise ValueError("no paper position to close")
            if lane=="copy":
                prior = c.execute("SELECT source FROM signal WHERE id=?",(pos["event"],)).fetchone()
                if not prior or prior["source"] != event["source"]:
                    raise ValueError("selling source does not match the tracked entry")
            quantity = D(pos["quantity"])
            if num(q.get("sell_quantity"))<quantity:
                raise ValueError("verified quote does not cover an exit; no fill")
            price = b*(1-HEDGE)
            cents = whole_cents(quantity*price*(1-FEE))
            c.execute("UPDATE accounts SET cash=cash+? WHERE lane=?",(cents,lane))
            c.execute("DELETE FROM positions WHERE lane=? AND mint=?",(lane,mint))
        c.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)",(sid,lane,mint,side,cents,str(price),str(quantity),stamp))
        c.execute("UPDATE signal SET state='filled' WHERE id=?",(sid,))
        c.commit()
        return dict(id=sid,lane=lane,side=side,mint=mint,**{"simulated_usd":str(D(cents)/100)})

def add_scout_exit(path,mint,reason,stamp=None):
    if not ok_addr(mint) or not isinstance(reason,str) or not 1<=len(reason)<=256:
        raise ValueError("provide the mint and reason for this virtual exit")
    stamp = now_s() if stamp is None else stamp
    sid = "scout-exit:"+mint+":"+str(stamp)
    with db(path) as c:
        c.execute("INSERT OR IGNORE INTO signal(id,lane,mint,side,observed,opened,source) VALUES(?,?,?,?,?,?,?)",
                  (sid,"scout",mint,"sell",stamp,stamp,reason))
    return sid

def status(path):
    with db(path) as c:
        get = lambda sql: [dict(row) for row in c.execute(sql)]
        return dict(mode="paper_only",equity_mark="not_estimated_without_verified_quotes",
                    accounts=get("SELECT lane, cash AS virtual_cash_cents FROM accounts"),
                    positions=get("SELECT lane,mint,basis AS cost_cents,quantity,entry_price FROM positions"),
                    fills=get("SELECT * FROM fills ORDER BY created DESC LIMIT 50"),
                    signals=get("SELECT id,lane,mint,side,observed,state FROM signal ORDER BY observed DESC LIMIT 100"))

def http_json(path,max_bytes=BODY_MAX):
    origin = "https://api.dexscreener.com"
    req = Request(origin+path,headers={"Accept":"application/json","User-Agent":"LocalMemecoinPaper/1.0"})
    with urlopen(req,timeout=8) as response:
        if not response.url.startswith(origin+"/"):
            raise ValueError("unexpected data origin redirect")
        raw=response.read(max_bytes+1)
    if len(raw)>max_bytes:
        raise ValueError("data response too large")
    return json.loads(raw)

def scout_profiles(limit):
    rows = http_json("/token-profiles/latest/v1")
    if not isinstance(rows,list):
        raise ValueError("unexpected DexScreener profile response")
    return dict(observed=now_s(),classification="promoted/self-reported leads; not verified announcements; no trading",
                leads=[{"mint":r["tokenAddress"],"source":"DexScreener profile"} for r in rows if isinstance(r,dict)
                       and r.get("chainId")=="solana" and ok_addr(r.get("tokenAddress"))][:limit])

def dex_markets(mint):
    if not ok_addr(mint):
        raise ValueError("invalid mint")
    rows = http_json("/token-pairs/v1/solana/"+mint)
    if not isinstance(rows,list):
        raise ValueError("unexpected DexScreener pair response")
    result=[]
    for p in rows:
        if not isinstance(p,dict) or p.get("chainId")!="solana" or not ok_addr(p.get("pairAddress")):
            continue
        base,quote=p.get("baseToken"),p.get("quoteToken")
        if not isinstance(base,dict) or not isinstance(quote,dict) or base.get("address")!=mint:
            continue
        x=p.get("txns") or {}; y=x.get("h24") or {}
        result.append(dict(pair=p["pairAddress"],quote_mint=quote.get("address"),dex=p.get("dexId"),
                           pair_created_ms=p.get("pairCreatedAt"),indicative_price=p.get("priceUsd"),
                           liquidity_usd=(p.get("liquidity") or {}).get("usd"),
                           reported_volume_h24_usd=(p.get("volume") or {}).get("h24"),
                           buys_h24=y.get("buys"),sells_h24=y.get("sells")))
    return dict(mint=mint,observed=now_s(),classification="indicative; not executable quotes or token-safety evidence",pools=result)

def secret_matches(expected, presented):
    try:
        return isinstance(presented,str) and hmac.compare_digest(expected.encode("ascii"),presented.encode("ascii"))
    except UnicodeEncodeError:
        return False

def receiver(path,port,secret,wallets):
    if not isinstance(secret,str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}",secret):
        raise ValueError("set a new random PAPER_HELIUS_AUTH secret (32+ URL-safe chars) in the process environment")
    if not wallets or any(not ok_addr(w) for w in wallets):
        raise ValueError("set PAPER_WATCH_WALLETS to an explicit comma-separated public-address allowlist")
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            super().setup()
        def log_message(self,*_):
            pass
        def reply(self,status_code,body):
            b=json.dumps(body).encode()
            self.send_response(status_code)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(b)))
            self.end_headers(); self.wfile.write(b)
        def do_POST(self):
            if self.path!="/helius":
                return self.reply(404,{"error":"unknown path"})
            auth=self.headers.get_all("Authorization",[])
            if len(auth)!=1 or not secret_matches(secret,auth[0]):
                return self.reply(403,{"error":"forbidden"})
            sizes=self.headers.get_all("Content-Length",[])
            if self.headers.get("Transfer-Encoding") is not None or len(sizes)!=1 or not sizes[0].isdigit():
                return self.reply(400,{"error":"Content-Length required"})
            if self.headers.get_content_type()!="application/json":
                return self.reply(415,{"error":"JSON required"})
            size=int(sizes[0])
            if not 0<size<=BODY_MAX:
                return self.reply(413,{"error":"invalid body size"})
            try:
                payload=json.loads(self.rfile.read(size))
                n=ingest(path,payload,wallets)
            except (ValueError,RecursionError,TimeoutError):
                return self.reply(400,{"error":"invalid webhook batch"})
            except sqlite3.Error:
                return self.reply(503,{"error":"queue temporarily unavailable"})
            return self.reply(200,{"queued":n,"mode":"paper_only"})
    return HTTPServer(("127.0.0.1",port),Handler)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",default=DB_DEFAULT)
    sub=parser.add_subparsers(dest="action",required=True)
    for n in ("init","status"): sub.add_parser(n)
    p=sub.add_parser("serve"); p.add_argument("--port",type=int,default=8790)
    p=sub.add_parser("profiles"); p.add_argument("--limit",type=int,choices=range(1,21),default=10)
    p=sub.add_parser("markets"); p.add_argument("mint")
    p=sub.add_parser("lead"); p.add_argument("mint"); p.add_argument("source")
    p=sub.add_parser("exit-lead"); p.add_argument("mint"); p.add_argument("reason")
    p=sub.add_parser("process"); p.add_argument("id"); p.add_argument("quote_file")
    a=parser.parse_args()
    try:
        if a.action=="profiles": out=scout_profiles(a.limit)
        elif a.action=="markets": out=dex_markets(a.mint)
        else:
            initialize(a.db)
            if a.action in {"init","status"}: out=status(a.db)
            elif a.action=="lead": out={"id":add_scout(a.db,a.mint,a.source)}
            elif a.action=="exit-lead": out={"id":add_scout_exit(a.db,a.mint,a.reason)}
            elif a.action=="process":
                with open(a.quote_file,encoding="utf-8") as file:
                    out=process(a.db,a.id,json.load(file))
            else:
                allow=set(filter(None,(s.strip() for s in os.getenv("PAPER_WATCH_WALLETS","").split(","))))
                with receiver(a.db,a.port,os.getenv("PAPER_HELIUS_AUTH",""),allow) as server:
                    print("Paper receiver at http://127.0.0.1:%s/helius (local only)"%a.port,flush=True)
                    server.serve_forever()
                return
        print(json.dumps(out,indent=2,sort_keys=True))
    except (ValueError,OSError,sqlite3.Error) as exc:
        print(str(exc),file=sys.stderr)
        raise SystemExit(2)

if __name__=="__main__":
    main()
