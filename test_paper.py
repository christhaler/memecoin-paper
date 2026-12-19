import json, tempfile, threading, unittest
from urllib.request import Request,urlopen
from urllib.error import HTTPError
import paper

MINT="A"*44
POOL="B"*44
WALLET="C"*44
SIG="D"*88
CLIENT_SECRET="Z"*43
CLOCK=1_800_000_000

def event(timestamp, signature=SIG, payer=WALLET):
    return {"type":"SWAP","timestamp":timestamp,"signature":signature,"feePayer":payer,
            "transactionError":None,"events":{"swap":{"nativeInput":{"account":payer,"amount":"50000000"},
            "tokenInputs":[],"tokenOutputs":[{"userAccount":payer,"mint":MINT,"rawTokenAmount":{"tokenAmount":"1400","decimals":3}}],
            "nativeOutput":None}}}

def good(at):
    return {"mint":MINT,"pair":POOL,"quote_at":at,"route_ok":True,"bid_usd":"0.020","ask_usd":"0.0203",
            "impact_fraction":"0.004","pool_created_at":at-5*86400,"liquidity_usd":130000,
            "volume_h24_usd":180000,"buys_h24":220,"sells_h24":150,
            "mint_authority_disabled":True,"freeze_authority_disabled":True,
            "standard_spl_verified":True,"largest_holder_fraction":"0.06","top_ten_holder_fraction":"0.24",
            "liquidity_controls_reviewed":True,"buy_notional_usd":"10","sell_notional_usd":"10",
            "sell_quantity":"1000"}

class DemoTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=self.temp.name+"/demo.sqlite3"
        paper.initialize(self.db)
    def state(self):
        return paper.status(self.db)
    def test_virtual_budgets_idempotent(self):
        paper.initialize(self.db)
        self.assertEqual(sum(r["virtual_cash_cents"] for r in self.state()["accounts"]),20_000)
        self.assertFalse(self.state()["fills"])
    def test_auth(self):
        self.assertTrue(paper.secret_matches(CLIENT_SECRET,CLIENT_SECRET))
        self.assertFalse(paper.secret_matches(CLIENT_SECRET,None))
        self.assertFalse(paper.secret_matches(CLIENT_SECRET,"Bearer "+CLIENT_SECRET))
        self.assertFalse(paper.secret_matches(CLIENT_SECRET,"ü"))
        with self.assertRaises(ValueError):
            paper.receiver(self.db,0,CLIENT_SECRET,set())
    def test_webhook_queue_dedupe_and_scope(self):
        self.assertEqual(paper.ingest(self.db,[event(CLOCK)],set(),CLOCK),0)
        self.assertEqual(paper.ingest(self.db,[event(CLOCK-901)],{WALLET},CLOCK),0)
        self.assertEqual(paper.ingest(self.db,[event(CLOCK),event(CLOCK)],{WALLET},CLOCK),1)
        self.assertEqual(paper.ingest(self.db,[event(CLOCK)],{WALLET},CLOCK),0)
        self.assertEqual(len(self.state()["signals"]),1)
        self.assertFalse(self.state()["fills"])
    def test_webhook_rejects_ambiguous_swap(self):
        x=event(CLOCK)
        x["events"]["swap"]["tokenOutputs"][0]["userAccount"]="E"*44
        self.assertEqual(paper.ingest(self.db,[x],{WALLET},CLOCK),0)
        with self.assertRaises(ValueError):
            paper.ingest(self.db,{}, {WALLET},CLOCK)
    def test_risk_rejects_open_and_fresh_gates(self):
        sid=paper.add_scout(self.db,MINT,"synthetic test source",CLOCK)
        with self.assertRaisesRegex(ValueError,"60-second"):
            paper.process(self.db,sid,good(CLOCK+59),CLOCK+59)
        cases={"pool_created_at":CLOCK+30,"route_ok":False,"liquidity_usd":99999,"impact_fraction":"0.012",
               "freeze_authority_disabled":False,"mint_authority_disabled":False,"sells_h24":2,
               "largest_holder_fraction":"0.15","top_ten_holder_fraction":"0.70","bid_usd":"NaN",
               "quote_at":CLOCK+20,"buy_notional_usd":"9","standard_spl_verified":None}
        for field,val in cases.items():
            with self.subTest(field=field):
                q=good(CLOCK+60); q[field]=val
                with self.assertRaises(ValueError):
                    paper.process(self.db,sid,q,CLOCK+60)
        self.assertFalse(self.state()["fills"])
    def test_buy_sell_and_separate_virtual_lanes(self):
        sid=paper.add_scout(self.db,MINT,"synthetic test source",CLOCK)
        result=paper.process(self.db,sid,good(CLOCK+60),CLOCK+60)
        self.assertEqual(result["simulated_usd"],"10")
        self.assertEqual({x["lane"]:x["virtual_cash_cents"] for x in self.state()["accounts"]},
                         {"scout":9000,"copy":10000})
        with self.assertRaisesRegex(ValueError,"already processed"):
            paper.process(self.db,sid,good(CLOCK+60),CLOCK+60)
        sell=paper.add_scout_exit(self.db,MINT,"synthetic exit",CLOCK+91)
        sell_q=good(CLOCK+151); sell_q.update(bid_usd="0.025",ask_usd="0.0253")
        with self.assertRaisesRegex(ValueError,"verified quote"):
            paper.process(self.db,sell,{**sell_q,"sell_quantity":"20"},CLOCK+151)
        self.assertEqual(paper.process(self.db,sell,sell_q,CLOCK+151)["side"],"sell")
        self.assertEqual(len(self.state()["fills"]),2)
        self.assertFalse(self.state()["positions"])
    def test_signal_expiry(self):
        sid=paper.add_scout(self.db,MINT,"synthetic test source",CLOCK)
        with self.assertRaisesRegex(ValueError,"expired"):
            paper.process(self.db,sid,good(CLOCK+901),CLOCK+901)
        self.assertEqual(self.state()["signals"][0]["state"],"expired")
    def test_wrong_trader_cannot_close_virtual_position(self):
        other="H"*44
        x=event(CLOCK); paper.ingest(self.db,[x],{WALLET,other},CLOCK)
        paper.process(self.db,"helius:"+SIG,good(CLOCK+60),CLOCK+60)
        y=event(CLOCK+120,"E"*88,other)
        y["events"]["swap"]={"nativeInput":None,
          "tokenInputs":y["events"]["swap"]["tokenOutputs"],"tokenOutputs":[],
          "nativeOutput":{"account":other,"amount":"500"}}
        self.assertEqual(paper.ingest(self.db,[y],{WALLET,other},CLOCK+120),1)
        with self.assertRaisesRegex(ValueError,"selling source"):
            paper.process(self.db,"helius:"+"E"*88,good(CLOCK+180),CLOCK+180)
    def test_receiver_http(self):
        server=paper.receiver(self.db,0,CLIENT_SECRET,{WALLET})
        t=threading.Thread(target=server.serve_forever,args=(0.05,),daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url="http://127.0.0.1:%s/helius"%server.server_port
        def post(auth,payload):
            body=json.dumps(payload).encode()
            req=Request(url,data=body,headers={"Authorization":auth,"Content-Type":"application/json"})
            with urlopen(req, timeout=1) as resp:
                return resp.status,json.load(resp)
        with self.assertRaises(HTTPError) as err:
            post("wrong",[event(paper.now_s())])
        self.assertEqual(err.exception.code,403)
        self.assertEqual(post(CLIENT_SECRET,[event(paper.now_s())])[1]["queued"],1)
        self.assertEqual(post(CLIENT_SECRET,[event(paper.now_s())])[1]["queued"],0)
        self.assertFalse(self.state()["fills"])

if __name__=="__main__":
    unittest.main()
