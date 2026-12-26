"""Turn-scoped routing for public research, independent of model tool arguments."""
from __future__ import annotations

import re


WEB_READ_TOOLS = frozenset({
    "browser_search", "browse_webpage", "browser_navigate", "browser_extract", "browser_close",
})
WEB_TABLE_TOOLS = frozenset({"fetch_table", "browser_extract_tables"})
WEB_TOOLS = WEB_READ_TOOLS | WEB_TABLE_TOOLS | {"browser_click", "browser_fill", "browser_screenshot"}
_URL = re.compile(r"https?://\S+", re.I)
_LOCAL_ONLY = re.compile(
    r"(?:不要|禁止|无需|不用|不允许|别|不)(?:再|去|使用)?(?:联网|上网|外网|网络搜索|搜索网页|访问网络)|"
    r"(?:仅|只)(?:用|看|使用|根据|分析|查询|基于)?(?:本地|上传|我提供|已有|当前|内部|工作区)|"
    r"\b(?:offline|local only|no (?:web|internet|online)|(?:don't|do not) (?:browse|search online))\b", re.I,
)
_LOCAL_CONTEXT = re.compile(
    r"工作区|工作目录|本地|知识库|上传|内部|数据库|文件夹|当前表|表(?:格)?(?:中|里|内)|我的数据|"
    r"\b(?:workspace|local|uploaded|database|folder|files?|my data|this table)\b", re.I,
)
_PUBLIC = re.compile(
    r"联网|上网|网上|官网|官方网站|互联网上?|(?:从|访问|抓取|爬取|打开|读取|搜索)(?:网页|网站)|网页表格|"
    r"公开(?:的)?(?:数据|资料|统计|年报|来源|原表)|"
    r"\b(?:online|web|internet|official (?:site|sources?)|public (?:data(?:sets?)?|sources?))\b", re.I,
)
_SEARCH = re.compile(
    r"搜索|搜集|搜一下|搜寻|搜一?搜|调研|主动获取|"
    r"(?:帮我找|找一下|寻找|查找|查一下).{0,60}(?:原表|年报|数据源|数据集|官方|全国|全球|中国|行业|公开|导入|下载)|"
    r"\b(?:search|research|look up|find (?:public|online|official))\b", re.I,
)
_MCP = re.compile(r"mcp__|(?<![a-z])mcp(?![a-z])", re.I)
_NO_MCP = re.compile(r"(?:不用|不使用|不要|禁止|不允许|不调用|别用|无需)(?:调用|使用)?\s*mcp|\b(?:no|without) mcp\b", re.I)
_MCP_ONLY = re.compile(r"(?:只|仅)(?:允许)?(?:用|使用|调用|通过)?\s*mcp|\bmcp only\b", re.I)
_SUPPLEMENT = re.compile(
    r"(?:补充|结合|补全|对标|对比|考虑|匹配|引入|获取|查[询找]|查一下|查询最新).{0,32}"
    r"(?:汇率|股价|利率|行情|行业(?:均值|增速|销量|数据)|公开市场|外部数据|宏观数据|GDP|天气|统计公报)|"
    r"(?:行业(?:均值|增速|平均水平)|全国市场|大盘|市场基准).{0,18}(?:对比|比较|对标)|"
    r"\b(?:supplement|enrich|compare|lookup|look up|latest)\b.{0,45}\b(?:exchange rates?|market data|benchmarks?|weather|stock prices?)\b", re.I,
)
_DATA = re.compile(
    r"数据|原表|表格|整理成表|统计|年报|销量|产量|营收|价格|人口|同比|环比|增速|趋势|导入|下载|汇率|行情|股价|利率|天气|指标|"
    r"\b(?:data(?:sets?)?|statistics|tables?|sales|revenues?|prices?|trends?|import|download|csv|xlsx|json|pdf)\b", re.I,
)
_INGEST = re.compile(r"表格|数据|原表|抓取|抓下来|爬取|提取|导入|下载|转成.{0,6}表|scrape|crawl|fetch|import|table|dataset|csv|xlsx|json|pdf", re.I)
_READ_ONLY = re.compile(r"(?:不要|不用|无需|不|别)(?:下载|导入|抓取|建表)|只(?:要|需|找|给|列出)(?:来源|链接|网址)|(?:do not|don't|no) (?:import|download)|links only", re.I)


def web_intent(message: str) -> str:
    text = str(message or "")
    if _LOCAL_ONLY.search(text):
        return "offline"
    has_url = bool(_URL.search(text))
    public = bool(_PUBLIC.search(text) or (_MCP.search(text) and not _NO_MCP.search(text)))
    supplement = bool(_SUPPLEMENT.search(text))
    if not has_url and not public and _LOCAL_CONTEXT.search(text):
        if not (supplement and re.search(r'补充|补全|引入|对标|外部|enrich|supplement', text, re.I)):
            return "offline"
    public = public or supplement
    if _READ_ONLY.search(text):
        return "read" if has_url or public or _SEARCH.search(text) else "offline"
    if has_url:
        request = _URL.sub(" ", text)
        asks_for_file = re.search(r"分析|计算|读取|analy[sz]e|read", request, re.I) and re.search(
            r"\.(?:csv|xlsx|json|pdf)\b", text, re.I,
        )
        if _MCP_ONLY.search(text):
            return 'data' if _INGEST.search(request) or asks_for_file else 'read'
        return "import" if _INGEST.search(request) or asks_for_file else ""
    if re.search(r"当前网页|当前页面|当前浏览器|current (?:web)?page", text, re.I):
        return "import" if _INGEST.search(text) else ""
    if public or _SEARCH.search(text):
        if _DATA.search(text) or _SUPPLEMENT.search(text):
            return "data"
        if public or re.search(r"调研|搜索|\b(?:search|research)\b", text, re.I):
            return "read"
    return ""


def supplied_urls(message: str):
    return [match.group().rstrip('.,;!?，。；！？）)]') for match in _URL.finditer(message)]


def allows_mcp(message: str) -> bool:
    return not _NO_MCP.search(message) and (not _URL.search(message) or mcp_only(message))


def mcp_only(message: str) -> bool:
    return bool(_MCP_ONLY.search(message))


def denied_web_tools(message: str) -> frozenset[str]:
    intent = web_intent(message)
    if intent == "offline":
        return WEB_TOOLS
    if intent == "read":
        return WEB_TABLE_TOOLS
    return frozenset()


def web_tools_for_turn(message: str) -> frozenset[str]:
    intent = web_intent(message)
    if intent == "data":
        return WEB_READ_TOOLS | WEB_TABLE_TOOLS
    if intent == "import":
        return (WEB_READ_TOOLS - {"browser_search"}) | WEB_TABLE_TOOLS
    if intent == "read":
        return WEB_READ_TOOLS - ({"browser_search"} if _URL.search(message) else set())
    return frozenset()
