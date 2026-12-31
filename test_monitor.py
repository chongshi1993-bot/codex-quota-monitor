import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import monitor as m

NOW = dt.datetime(2026,12,31,15,40,tzinfo=m.UTC)

def item(title, body="", *, source="X 官方直连 @thsottiaux", official=True, link="https://x.com/thsottiaux/status/123", date=NOW):
    return m.Item(source,official,title,body,link,date)

class MonitorTests(unittest.TestCase):
    def test_done(self):
        self.assertEqual(m.classify(item("We just reset Codex usage limits for everyone")),"重置完成措辞")
    def test_news_headlines(self):
        self.assertEqual(m.classify(item("OpenAI resets Codex usage limits",official=False)),"重置完成措辞")
        self.assertEqual(m.classify(item("ChatGPT limits set to reset again",official=False)),"预计重置")
        self.assertEqual(m.classify(item("ChatGPT resets may shift weekly quotas",official=False)),"待核实")
    def test_plan(self):
        self.assertEqual(m.classify(item("We will reset Codex quota tomorrow")),"预计重置")
    def test_unsure(self):
        self.assertEqual(m.classify(item("Codex limits might be reset tomorrow")),"待核实")
    def test_question(self):
        self.assertIsNone(m.classify(item("When does my Codex quota reset?")))
    def test_unrelated(self):
        self.assertIsNone(m.classify(item("Codex password reset and security updates")))
        self.assertIsNone(m.classify(item("Codex API rate limits increased")))
        self.assertIsNone(m.classify(item("ChatGPT login issues resolved")))
    def test_no_false_official(self):
        _,desc=m.format_message(item("Codex usage limits were reset",official=False,source="Google News"),"重置完成措辞")
        self.assertIn("尚未获官方确认",desc)
    def test_timezone(self):
        self.assertEqual(m.beijing(NOW),"2026-12-31 23:40:00 北京时间")
        _,desc=m.format_message(item("We will reset Codex quota at 2026-12-31T18:00:00Z"),"预计重置")
        self.assertIn("2027-01-01 02:00:00 北京时间",desc)
    def test_dedupe(self):
        a=item("We just reset Codex usage limits for everyone")
        b=item(a.title+" - News Site",link="https://news.example/reset")
        self.assertTrue(set(m.keys(a,m.classify(a))) & set(m.keys(b,m.classify(b))))
        self.assertEqual(m.canonical("https://twitter.com/name/status/123?s=20"),m.canonical(a.link))
    def test_phase_update(self):
        a=item("We will reset Codex quota tomorrow")
        b=item("We just reset Codex quota")
        self.assertFalse(set(m.keys(a,m.classify(a))) & set(m.keys(b,m.classify(b))))
    def test_selection(self):
        s={"start":(NOW-dt.timedelta(hours=2)).isoformat(),"seen":{}}
        a=item("We just reset Codex quota")
        old=item(a.title,date=NOW-dt.timedelta(days=1))
        missing=item(a.title,date=None)
        self.assertEqual(m.select([a,old,missing],s,NOW),[(a,"重置完成措辞")])
        for k in m.keys(a,m.classify(a)): s["seen"][k]=NOW.isoformat()
        self.assertEqual(m.select([a],s,NOW),[])
    def test_feed_parser(self):
        raw=b'<rss><channel><item><title>Codex quota reset</title><description>We will reset Codex limits tomorrow</description><link>https://example.com/a</link><pubDate>Thu, 31 Dec 2026 15:40:00 GMT</pubDate></item></channel></rss>'
        results=m.parse_feed(raw,"RSS")
        self.assertEqual(results[0].published,NOW)
        self.assertEqual(m.classify(results[0]),"预计重置")
        atom=b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Codex quota reset</title><link href="https://example.com/a"/><updated>2026-12-31T15:40:00Z</updated></entry></feed>'
        self.assertEqual(m.parse_feed(atom,"Atom")[0].published,NOW)
    def test_state_day(self):
        s={"day":"2026-12-30","attempts":4,"seen":{}}
        m.prepare(s,NOW)
        self.assertEqual(s["attempts"],0)
    def test_send_response(self):
        with patch.object(m,"req",return_value=b'{"code":0}') as request:
            self.assertTrue(m.send("SCTexample","test","body"))
            self.assertIn(b"title=test",request.call_args.kwargs["data"])
        with patch.object(m,"req",return_value=b'{"code":1}'):
            self.assertFalse(m.send("SCTexample","test","body"))
    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d, patch.object(m,"STATE",Path(d)/"state.json"):
            s=m.load_state()
            m.prepare(s,NOW)
            m.save_state(s)
            self.assertEqual(m.load_state(),s)

if __name__=="__main__":
    unittest.main()
