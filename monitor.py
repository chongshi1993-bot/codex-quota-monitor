"""Codex quota news monitor. Python 3.11+, standard library only."""
import argparse
import concurrent.futures
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
BJ = ZoneInfo("Asia/Shanghai")
STATE = Path("state.json")
MAX_ATTEMPTS = 4  # reserve at least one of Turbo's five daily messages
LOOKBACK = dt.timedelta(hours=72)
MAX_BYTES = 8_000_000
UA = "CodexQuotaNewsMonitor/1.0 (RSS reader)"
def now():
    return dt.datetime.now(UTC)

def clean(s):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", s or "")).split())

def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()

def canonical(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    if p.hostname.lower() in ("twitter.com", "www.twitter.com", "x.com", "www.x.com"):
        m = re.search(r"/status/(\d+)", p.path)
        if m:
            return "https://x.com/i/status/" + m.group(1)
    if p.hostname in ("www.bing.com", "bing.com") and p.path == "/news/apiclick.aspx":
        target = urllib.parse.parse_qs(p.query).get("url", [""])[0]
        if target and target != url and urllib.parse.urlsplit(target).hostname not in ("bing.com", "www.bing.com"):
            return canonical(target) or url
    # Preserve opaque query strings and official changelog anchors; remove trackers only.
    q = [(k,v) for k,v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if not k.lower().startswith("utm_") and k.lower() not in ("gclid","fbclid")]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), p.fragment))

def parse_date(s):
    if not s:
        return None
    try:
        v = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            v = email.utils.parsedate_to_datetime(s)
        except (ValueError, TypeError, OverflowError):
            return None
    return v.astimezone(UTC) if v and v.tzinfo else None

def beijing(t):
    return t.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S 北京时间") if t else "未提供明确时区的时间"

def req(url, *, headers=None, data=None):
    r = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(r, timeout=15) as resp:
        b = resp.read(MAX_BYTES + 1)
        if len(b) > MAX_BYTES:
            raise ValueError("response too large")
        return b

@dataclass
class Item:
    source: str
    official: bool
    title: str
    body: str
    link: str
    published: dt.datetime | None
    ident: str = ""

def localname(el):
    return el.tag.rsplit("}",1)[-1]

def field(el, *names):
    for name in names:
        for child in el:
            if localname(child) == name:
                value = "".join(child.itertext()).strip()
                if value:
                    return value
    return ""

def parse_feed(raw, name, official=False):
    # ElementTree doesn't expand external entities. Reject DTDs as well.
    if re.search(br"<!\s*(DOCTYPE|ENTITY)", raw, re.I):
        raise ValueError("DTD not allowed")
    root = ET.fromstring(raw)
    if localname(root) not in ("rss", "feed", "RDF"):
        raise ValueError("not RSS/Atom")
    out = []
    for el in root.iter():
        if localname(el) not in ("entry", "item"):
            continue
        link = ""
        for child in el:
            if localname(child) == "link" and child.get("rel","alternate") == "alternate":
                link = child.get("href") or (child.text or "").strip()
                if link:
                    break
        link = canonical(link)
        title = clean(field(el,"title"))
        desc = clean(field(el,"description","summary","content","encoded"))[:1600]
        date = parse_date(field(el,"updated","pubDate","published","date"))
        if title and link:
            out.append(Item(name,official,title,desc,link,date,field(el,"guid","id")))
    return out

def news(query, engine):
    if engine == "google":
        return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q":query,"hl":"en-US","gl":"US","ceid":"US:en"})
    return "https://www.bing.com/search?" + urllib.parse.urlencode({"q":query,"format":"rss"})

FEEDS = [
    ("OpenAI 官方新闻", True, "https://openai.com/news/rss.xml"),
    ("OpenAI Codex 更新日志", True, "https://learn.chatgpt.com/docs/changelog/rss.xml"),
    ("OpenAI 服务状态", True, "https://status.openai.com/history.atom"),
    ("Google News · Codex", False, news('("Codex" OR "ChatGPT") ("quota reset" OR "limits reset" OR "reset usage limits" OR "rate limits reset") when:3d',"google")),
    ("Google News · 中文", False, news('("Codex" OR "ChatGPT") (额度重置 OR 用量重置 OR 限额重置) when:3d',"google")),
    ("Google News · Tibo", False, news('("Tibo" OR "Thibault Sottiaux" OR "thsottiaux") (Codex OR ChatGPT) (reset OR quota OR limits) when:3d',"google")),
    ("Bing · Tibo 公开索引", False, news('(site:x.com/thsottiaux OR site:twitter.com/thsottiaux OR "Thibault Sottiaux") (reset OR quota OR "usage limits")',"bing")),
    ("Bing · OpenAI 公开索引", False, news('(site:x.com/OpenAI OR site:x.com/OpenAIDevs OR site:openai.com) Codex (reset OR quota OR "usage limits")',"bing")),
]

def fetch_feed(feed):
    name, official, url = feed
    return parse_feed(req(url), name, official)

def fetch_x(token):
    # Explicit opt-in only; X bills according to its own pricing.
    query = "(from:thsottiaux OR from:OpenAI OR from:OpenAIDevs OR from:OpenAIDev) (reset OR resets OR resetting OR replenished OR quota OR limits OR allowance) -is:retweet"
    url = "https://api.x.com/2/tweets/search/recent?" + urllib.parse.urlencode(
        {"query":query,"max_results":50,"tweet.fields":"created_at,author_id","expansions":"author_id","user.fields":"username"})
    payload = json.loads(req(url,headers={"Authorization":"Bearer "+token}))
    if payload.get("errors") and not payload.get("data"):
        raise ValueError("X response contains errors")
    users = {str(x["id"]):x.get("username","") for x in payload.get("includes",{}).get("users",[])}
    allowed = {"thsottiaux","openai","openaidevs","openaidev"}
    result = []
    for post in payload.get("data",[]):
        handle = users.get(str(post.get("author_id")),"")
        if handle.lower() not in allowed:
            continue
        text = clean(post.get("text",""))
        result.append(Item("X 官方直连 @"+handle,True,text,text,
                           "https://x.com/"+handle+"/status/"+post["id"],parse_date(post.get("created_at")),post["id"]))
    if payload.get("meta",{}).get("next_token"):
        print("注意：X 本轮超过 50 条，未分页以控制费用。")
    return result

TARGET = re.compile(r"\b(?:codex|chatgpt|gpt[- ]?\d+(?:\.\d+)?)\b|聊天机器人", re.I)
QUOTA = re.compile(r"\b(?:quotas?|allowances?|(?:usage|rate|message|weekly|daily|5.hour|token)\s+limits?|limits?|credits?|usage caps?)\b|额度|限额|用量|次数",re.I)
RESET = re.compile(r"\b(?:reset(?:s|ting)?|replenish(?:ed|ing|es)?|refresh(?:ed|ing|es)?|refill(?:ed|ing|s)?|restock(?:ed|ing|s)?)\b|重置|清零|恢复额度|补充额度",re.I)
COMPLETE = re.compile(r"\b(?:we(?:'ve| have)?\s+(?:just\s+)?reset|(?:limits?|quotas?|allowances?|credits?)\s+(?:have been|has been|were|was|are|is)\s+(?:now\s+)?(?:reset|replenished|refreshed|refilled)|reset\s+(?:is\s+)?(?:complete|completed|done)|reset\s+(?:everyone|all users)|openai\s+(?:has\s+)?resets?\s+(?:the\s+)?(?:codex|chatgpt)\s+(?:usage\s+)?(?:limits?|quotas?))\b|已重置|重置完成|已经重置|已恢复额度",re.I)
PLAN = re.compile(r"\b(?:will|going to|plan(?:ning)? to|expect(?:ed)?|scheduled|set to reset|soon|tomorrow|upcoming|next reset)\b|即将|预计|计划|将于|明天|稍后",re.I)
UNCERTAIN = re.compile(r"\b(?:rumou?r|maybe|might|could|may (?:be|reset|shift|change|restore)|unconfirmed|not yet|hasn't|haven't|won't|didn't|not reset|no reset|if we|if the|whether)\b|传闻|可能|尚未|未重置|不确定|不会重置",re.I)
ORDINARY = re.compile(r"\b(?:my (?:usage|quota|limit)|your (?:weekly|daily|5.hour) (?:usage|limit)|how (?:to|do|can|does)|when (?:does|do|will) (?:my|your|the) (?:(?:codex|chatgpt|gpt)\s+)?(?:limit|quota|usage)|password|api key|factory reset)\b|如何重置|我的额度|什么时候重置我的|重置密码",re.I)
TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})\b")

def classify(item):
    s = item.title + " " + item.body
    if not (TARGET.search(s) and QUOTA.search(s) and RESET.search(s)):
        return None
    if ORDINARY.search(item.title) or ORDINARY.search(s[:300]):
        return None
    if item.source == "OpenAI 服务状态" and not re.search(r"(?:quota|usage limit|rate limit|额度|限额).{0,100}(?:reset|重置)|(?:reset|重置).{0,100}(?:quota|usage limit|rate limit|额度|限额)",s,re.I):
        return None
    # Official status requires a trusted direct endpoint and explicit claim; uncertain wording takes priority.
    if UNCERTAIN.search(s) or "?" in item.title or "？" in item.title:
        return "待核实"
    if PLAN.search(s) and not COMPLETE.search(s):
        return "预计重置"
    if COMPLETE.search(s) and not PLAN.search(s):
        return "重置完成措辞"
    return "重置相关消息"

def keys(item, status):
    # Phase is included so the same article changing from planned to completed can notify.
    title = re.sub(r"\s+[-–—]\s+[^-–—]{1,90}$","",item.title)
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+","",title.lower())
    return [digest(status+"|url|"+canonical(item.link)),
            digest(status+"|title|"+normalized)]

def format_message(item,status):
    trust = "官方直接来源（请核对原文）" if item.official else "公开搜索线索，尚未获官方确认"
    if item.official and status == "待核实":
        trust = "官方来源中的不确定表述，不能视为确认"
    audience = []
    for pat,label in [(r"\bpro\b","Pro"),(r"\bplus\b","Plus"),(r"\bteam\b|\bbusiness\b","Team/Business"),
                      (r"\benterprise\b","Enterprise"),(r"\ball users\b|\beveryone\b|所有用户","所有用户")]:
        if re.search(pat,item.title+" "+item.body,re.I):
            audience.append(label)
    times = list(dict.fromkeys(beijing(t) for m in TIME.finditer(item.title+" "+item.body)
                              if (t:=parse_date(m.group()))))
    excerpt = item.body if item.body != item.title else ""
    # Escape Markdown syntax in untrusted titles/excerpts.
    def safe(s):
        return re.sub(r"([\\`*_{}\[\]<>|])",r"\\\1",s)
    desc = [
        "**消息来源：** "+item.source,
        "**状态：** "+status+"；"+trust,
        "**发布时间/更新时间：** "+beijing(item.published),
        "**适用范围线索：** "+("、".join(audience) if audience else "原文未明确，需核对"),
        "**重置时间：** "+("原文中带时区的时间："+ "；".join(times)+"（请核对是否指重置）" if times else "未提取到可无歧义换算的具体时间，请查看原文"),
        "**原文标题：** "+safe(item.title[:400]),
    ]
    if excerpt:
        desc.append("**原文摘要：** "+safe(excerpt[:550]))
    desc.extend(["**来源链接（搜索结果可能跳转）：** "+item.link,
                 "本通知是关键词自动筛选，不代表你的个人额度已恢复。"])
    return "Codex额度｜"+status, "\n\n".join(desc)

def send(key,title,body):
    if not re.fullmatch(r"SCT[A-Za-z0-9_-]+",key or ""):
        raise ValueError("请设置 Server酱 Turbo 的 SCT SendKey")
    try:
        payload = json.loads(req("https://sctapi.ftqq.com/"+key+".send",
                                 data=urllib.parse.urlencode({"title":title,"desp":body}).encode(),
                                 headers={"Content-Type":"application/x-www-form-urlencoded"}))
        if payload.get("code") != 0:
            print("Server酱拒绝消息（未记录为成功）",file=sys.stderr)
            return False
        return True
    except Exception as exc:
        # Never log exception URL, request, response body or key.
        print("Server酱发送失败："+type(exc).__name__,file=sys.stderr)
        return False

def load_state():
    if not STATE.exists():
        return {"version":1,"start":None,"seen":{},"day":"","attempts":0}
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state.get("version") != 1 or not isinstance(state.get("seen"),dict):
        raise ValueError("state.json invalid; do not overwrite")
    return state

def save_state(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state,ensure_ascii=False,sort_keys=True,indent=2)+"\n",encoding="utf-8")
    temp.replace(STATE)

def prepare(state,current):
    day = current.astimezone(BJ).date().isoformat()
    if state["day"] != day:
        state["day"],state["attempts"] = day,0
    cutoff = current - dt.timedelta(days=14)
    state["seen"] = {k:v for k,v in state["seen"].items() if (parse_date(v) or current) >= cutoff}

def select(items,state,current):
    start = parse_date(state["start"]) or current
    candidates=[]
    for i in items:
        status=classify(i)
        # Exclude missing dates; do not announce unknown-age results as new.
        if not status or not i.published or i.published < max(start,current-LOOKBACK) or i.published > current+dt.timedelta(minutes=15):
            continue
        if any(k in state["seen"] for k in keys(i,status)):
            continue
        candidates.append((i,status))
    return sorted(candidates,key=lambda p:(p[0].official,p[0].published),reverse=True)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["scan","test","dry-run"],default="scan")
    args=parser.parse_args()
    current=now()
    state=load_state()
    prepare(state,current)
    key=os.environ.get("SERVERCHAN_SENDKEY","")
    if args.mode == "test":
        if state["attempts"] >= MAX_ATTEMPTS:
            print("达到本程序当日发送上限"); return 1
        state["attempts"]+=1
        save_state(state)
        return 0 if send(key,"Codex额度监控测试","GitHub Actions 云端微信推送测试成功："+beijing(current)) else 1
    items=[]
    errors=0
    successes=0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        tasks={pool.submit(fetch_feed,feed):feed[0] for feed in FEEDS}
        token=os.environ.get("X_BEARER_TOKEN","")
        if os.environ.get("ENABLE_X_API") == "true":
            if token:
                tasks[pool.submit(fetch_x,token)]="X API"
            else:
                print("X API 已启用但未配置 Token"); errors+=1
        for f in concurrent.futures.as_completed(tasks):
            name=tasks[f]
            try:
                result=f.result()
                items.extend(result)
                successes+=1
                print(f"{name}: {len(result)} 条，其中 {sum(i.published is not None for i in result)} 条有时间")
            except Exception as exc:
                errors+=1
                print(f"{name}: 获取失败（{type(exc).__name__}）")
    if not successes:
        print("所有来源获取失败，请检查日志。",file=sys.stderr)
        return 1
    if args.mode == "dry-run":
        # Diagnostic: show recent match counts, no state changes and no push.
        count=sum(bool(classify(i)) and bool(i.published) and i.published >= current-LOOKBACK for i in items)
        print(f"预览：最近72小时候选 {count} 条；无推送")
        return 0
    if not key or not re.fullmatch(r"SCT[A-Za-z0-9_-]+",key):
        print("缺少有效 SCT Secret，未建立监控基线",file=sys.stderr)
        return 1
    if not state["start"]:
        state["start"]=current.isoformat()
        save_state(state)
        print("首次扫描：记录启动时间，不推送历史消息。")
        return 0
    candidates=select(items,state,current)
    print(f"新候选 {len(candidates)} 条")
    failed=False
    for i,status in candidates:
        ids=keys(i,status)
        if any(k in state["seen"] for k in ids):
            continue
        if state["attempts"] >= MAX_ATTEMPTS:
            print("达到当日发送上限，剩余候选将在后续扫描重新评估")
            break
        state["attempts"]+=1
        save_state(state)
        title,body=format_message(i,status)
        if send(key,title,body):
            for k in ids:
                state["seen"][k]=current.isoformat()
            save_state(state)
            print("已提交微信消息："+status)
        else:
            failed=True
            break  # don't burn daily quota on repeatedly failing key
    save_state(state)
    return int(failed)

if __name__=="__main__":
    sys.exit(main())
