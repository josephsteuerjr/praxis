"""Exercise the real SDK parser and serializer against inert responses. Never log headers."""
import json, os, unittest, secrets
from unittest.mock import patch
import httpx
import llm, run_patience
from localharness import boot, endpoint_credentials as keys

def stream(model, tool):
    rows = []
    def add(kind, **body):
        rows.append("event: "+kind+"\ndata: "+json.dumps(dict(type=kind,**body))+"\n\n")
    add("message_start",message=dict(id="m",type="message",model=model,role="assistant",
        content=[],stop_reason=None,stop_sequence=None,usage=dict(input_tokens=2,output_tokens=0)))
    if tool:
        add("content_block_start",index=0,content_block=dict(type="thinking",thinking="",signature=""))
        add("content_block_delta",index=0,delta=dict(type="thinking_delta",thinking="fixture"))
        add("content_block_delta",index=0,delta=dict(type="signature_delta",signature="s-test"))
        add("content_block_stop",index=0)
        add("content_block_start",index=1,content_block=dict(type="tool_use",id="i",name="inspect",input={}))
        add("content_block_delta",index=1,delta=dict(type="input_json_delta",partial_json='{"n":1}'))
        add("content_block_stop",index=1)
    else:
        add("content_block_start",index=0,content_block=dict(type="text",text=""))
        add("content_block_delta",index=0,delta=dict(type="text_delta",text="ok"))
        add("content_block_stop",index=0)
    add("message_delta",delta=dict(stop_reason="tool_use" if tool else "end_turn",stop_sequence=None),usage=dict(output_tokens=9))
    add("message_stop")
    return httpx.Response(200,headers={"content-type":"text/event-stream"},content="".join(rows).encode())

class Wire(unittest.TestCase):
    def setUp(self):
        self.base="https://api.kimi.com/coding"
        self.key,self.other,self.fallback,self.openai=[secrets.token_hex(18) for _ in range(4)]
        self.cfg=keys.bind({},dict(framework="anthropic",base_url=self.base,key=self.key,model="k3.1-pro",
          fallback_model="model2",fallback_framework="anthropic",fallback_base_url="https://reserve.invalid",fallback_key=self.fallback))
        self.judge=dict(model="judge",framework="anthropic",base_url="https://judge.invalid",key=self.other)
        self.seen=[]
        self.status=200
        def handler(req):
            self.seen.append(req)
            if self.status==307:
                return httpx.Response(307,headers={"location":"https://unexpected.invalid/v1/messages"})
            if self.status!=200:
                return httpx.Response(self.status,json={"type":"error","error":{"type":"authentication_error","message":"fixture"}})
            payload=json.loads(req.content)
            return stream(payload["model"],len(self.seen)==1)
        self.enterContext(patch.object(httpx.HTTPTransport,'handle_request',lambda _,req:handler(req)))
        self.enterContext(patch.dict(os.environ,{},clear=False))
        os.environ.pop('PRAXIS_TEST',None)
        self.enterContext(patch.dict(llm._CLIENTS,{},clear=True))
        self.enterContext(patch.dict(llm._TEST_CLIENTS,{},clear=True))
        self.enterContext(patch.object(llm,'_config',side_effect=self.config))
    def config(self):
        return llm._normalize(boot._brain_config({'model':json.loads(json.dumps(self.cfg)),'evaluator':self.judge}))
    def ask(self,alias="voice_primary",model="k3.1-pro",msgs=None):
        return llm._call(alias,model,_resolved=True,system="",messages=msgs or [dict(role="user",content="hello")],
                tools=[dict(name="inspect",description="test",input_schema=dict(type="object",properties={}))],
                max_tokens=256,thinking=None)
    def check_request(self,req,path,key):
        self.assertEqual(str(req.url),path)
        self.assertTrue(req.headers.get_list("x-api-key")==[key],"wrong or duplicate credential")
        self.assertFalse("authorization" in req.headers)
        self.assertEqual(req.headers["anthropic-version"],"2023-06-01")
        self.assertIs(json.loads(req.content)["stream"],True)
    def test_roundtrip(self):
        alt=keys.bind(self.cfg,dict(self.cfg,base_url="https://api.openai.com/v1",framework="openai",key=self.openai),edited=("key",))
        self.assertTrue(keys.key_for_runtime(alt)==self.openai)
        self.cfg=keys.bind(alt,dict(alt,framework="anthropic",base_url=self.base))
        self.assertTrue(keys.key_for_runtime(self.cfg)==self.key)
        first=self.ask()
        self.assertEqual(first.blocks[-1]["input"],{"n":1})
        msgs=[dict(role="user",content="hello"),dict(role="assistant",content=first.blocks),
           dict(role="user",content=[dict(type="tool_result",tool_use_id="i",content="yes")])]
        self.assertEqual(self.ask(msgs=msgs).text,"ok")
        self.assertEqual(json.loads(self.seen[-1].content)["messages"][-2]["content"][0]["signature"],"s-test")
        self.ask("voice_fallback","model2")
        self.ask("evaluator_primary","judge")
        for r in self.seen[:2]:
            self.check_request(r,self.base+"/v1/messages",self.key)
        self.check_request(self.seen[2],"https://reserve.invalid/v1/messages",self.fallback)
        self.check_request(self.seen[3],"https://judge.invalid/v1/messages",self.other)
    def test_catalog_probe(self):
        from localharness import python_desktop_commands
        from unittest.mock import MagicMock
        import io
        for tail in ("","/v1/"):
            opener=MagicMock()
            opener.open.return_value.__enter__.return_value=io.BytesIO(b'{"data":[{"id":"k3.1-pro"}]}')
            with patch("urllib.request.build_opener",return_value=opener):
                result=python_desktop_commands.probe_model(self.base+tail,self.key,"anthropic")
            self.assertTrue(result["ok"])
            req=opener.open.call_args.args[0]
            self.assertEqual(req.full_url,self.base+"/v1/models")
            self.assertTrue(req.get_header("X-api-key")==self.key)
            self.assertNotIn("Authorization",req.headers)
            self.assertNotIn(self.key,str(result))

    def test_version_suffix(self):
        self.cfg=keys.bind(self.cfg,dict(self.cfg,base_url=self.base+"/v1/"),edited=("key",))
        self.ask()
        self.check_request(self.seen[0],self.base+"/v1/messages",self.key)
    def test_ambient(self):
        os.environ["ANTHROPIC_AUTH_TOKEN"]=secrets.token_hex(17)
        self.ask()
        self.check_request(self.seen[0],self.base+"/v1/messages",self.key)
    def test_redirect(self):
        self.status=307
        with self.assertRaises(Exception): self.ask()
        self.assertEqual(len(self.seen),1)
    def test_rejected(self):
        for status in (401,403,404):
            self.seen.clear()
            self.status=status
            with self.assertRaises(Exception) as e: self.ask()
            self.assertEqual(len(self.seen),1)
            f=run_patience.classify_model_error(e.exception)
            self.assertEqual((f.disposition,f.status_code),("permanent",status))
