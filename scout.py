"""Public Solana candidate intake. This file cannot submit any type of order."""
from datetime import datetime, timezone
import json, re, time
from urllib.request import Request, urlopen

DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools"
BASE58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
QUOTE_MINTS = {"So11111111111111111111111111111111111111112",
               "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}
def fetch(url):
    with urlopen(Request(url, headers={"Accept":"application/json","User-Agent":"PaperScout/1.0"}),timeout=10) as f:
        raw = f.read(2_000_001)
        if len(raw) > 2_000_000: raise ValueError("response too large")
        return json.loads(raw)
def valid(value):
    return isinstance(value,str) and BASE58.fullmatch(value) is not None
def gate_pair(pair, now):
    if (pair.get("chainId") != "solana" or not valid(pair.get("pairAddress"))
        or pair.get("quoteToken",{}).get("address") not in QUOTE_MINTS):
        return ["unsupported_pair"]
    try:
        age=(now*1000-int(pair["pairCreatedAt"]))/3_600_000
        liq=float(pair["liquidity"]["usd"]); vol=float(pair["volume"]["h24"])
        c=pair["txns"]["h24"]; buys=int(c["buys"]); sells=int(c["sells"])
        if not (0 <= age < 1_000_000 and 0 <= liq < 1e14 and 0 <= vol < 1e14 and buys >= 0 and sells >= 0):
            return ["invalid_market_data"]
        return [label for label,failed in (("pool_under_72h",age<72),("liquidity_under_100k",liq<100000),
                ("volume_under_100k",vol<100000),("under_100_trades",buys+sells<100),("under_25_sells",sells<25)) if failed]
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return ["missing_market_data"]
def sweep():
    seen={}; errors={}
    def add(mint, source):
        if valid(mint) and mint not in QUOTE_MINTS: seen.setdefault(mint,set()).add(source)
    try:
        for p in fetch(DEX+"/token-profiles/latest/v1")[:25]:
            if p.get("chainId")=="solana": add(p.get("tokenAddress"),"dex-profile")
    except Exception as e: errors["dex-profile"]=type(e).__name__
    try:
        for p in fetch(GECKO)["data"][:20]:
            for side in ("base_token","quote_token"):
                pid=p["relationships"][side]["data"]["id"]
                if pid.startswith("solana_"): add(pid.removeprefix("solana_"),"gecko-new-pool")
    except Exception as e: errors["gecko-new-pool"]=type(e).__name__
    pairs={}; tokens=list(seen); now=time.time()
    for i in range(0,len(tokens),30):
        try:
            for p in fetch(DEX+"/tokens/v1/solana/"+",".join(tokens[i:i+30])):
                mint=p.get("baseToken",{}).get("address")
                if mint in seen: pairs.setdefault(mint,[]).append(p)
        except Exception as e: errors["dex-pairs-"+str(i)]=type(e).__name__
    out=[]
    for mint,sources in seen.items():
        scored=[(gate_pair(p,now),p) for p in pairs.get(mint,[])]
        scored.sort(key=lambda t:len(t[0]) if "unsupported_pair" not in t[0] else 99)
        flags, pair=scored[0] if scored else (["market_pair_missing"],{})
        out.append({"mint":mint,"sources":sorted(sources),"pair":pair.get("pairAddress"),
                    "symbol":pair.get("baseToken",{}).get("symbol"),"entry":False,
                    "flags":flags or ["requires_verified_roundtrip_quote_and_onchain_risk"]})
    return {"checked_at":datetime.now(timezone.utc).isoformat(),"demos":0,"candidates":out,"source_errors":errors,
            "note":"Profiles are not verified launches. This scanner does not buy or sell."}
if __name__=="__main__":
    print(json.dumps(sweep(),ensure_ascii=False,indent=2))
