#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MedNotes 每日数据生成器（服务端执行，GitHub Actions 每日 11:00 运行）
产出 data/papers.json / data/mednews.json / data/briefing.json / data/douban.json，
供客户端打开页面时直接读取（同源静态数据，秒开、稳定，不依赖外部代理）。
结构完全对齐客户端 modules/*.js 的 loadLocal* 读取 schema。
每个数据源独立容错：单源失败不影响整体，至少产出可用 JSON。
"""
import json
import os
import random
import re
import ssl
import time
import urllib.request
import urllib.parse
import html
import datetime
import sys
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

UA = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36 MedNotes-Daily'}
TIMEOUT = 15
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def fetch(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read().decode('utf-8', 'ignore')

def fetch_json(url, timeout=TIMEOUT):
    return json.loads(fetch(url, timeout))

def clean_text(v):
    v = v.replace('<![CDATA[', '').replace(']]>', '')
    v = re.sub(r'\[!--begin:[a-zA-Z]+--\][\s\S]*?\[!--end:[a-zA-Z]+--\]', ' ', v)
    v = re.sub(r'<!--[\s\S]*?-->', ' ', v)
    v = re.sub(r'\[!--[\s\S]*?--\]', ' ', v)
    v = re.sub(r'&#\d+;', ' ', v)
    for a, b in [('&lt;','<'),('&gt;','>'),('&quot;','"'),('&amp;','&'),('&#39;',"'"),('&nbsp;',' ')]:
        v = v.replace(a, b)
    v = re.sub(r'<[^>]+>', ' ', v)
    return re.sub(r'\s+', ' ', v).strip()

def parse_rss(xml_text, source_name, limit, english=False, kw=None):
    """解析 RSS 2.0 (<item>) 与 Atom (<entry>) 混合"""
    items = []
    # RSS 2.0 / RDF(RSS 1.0，item 可带 rdf:about 等属性)
    for m in re.finditer(r'<item(?:\s[^>]*)?>([\s\S]*?)</item>', xml_text):
        block = m.group(1)
        def tag(n):
            mm = re.search(r'<%s[^>]*>([\s\S]*?)</%s>' % (n, n), block, re.I)
            return clean_text(mm.group(1)) if mm else ''
        title, link = tag('title'), tag('link')
        if not title or not link or not re.match(r'^https?://', link):
            continue
        if re.search(r'news\.google\.com|rsshub', link, re.I):
            continue
        pub = tag('pubDate')
        desc = tag('description')
        if len(desc) > 160:
            desc = desc[:160] + '…'
        items.append({'title': title, 'link': link, 'time': pub, 'source': source_name,
                      'summary': desc, 'english': english})
        if len(items) >= limit:
            break
    if not items:
        # Atom <entry>
        for m in re.finditer(r'<entry(?:\s[^>]*)?>([\s\S]*?)</entry>', xml_text):
            block = m.group(1)
            def atag(n):
                mm = re.search(r'<%s[^>]*>([\s\S]*?)</%s>' % (n, n), block, re.I)
                return clean_text(mm.group(1)) if mm else ''
            title = atag('title')
            link = ''
            lm = re.search(r'<link[^>]*href="([^"]+)"', block)
            if lm:
                link = html.unescape(lm.group(1))
            elif re.search(r'<link[^>]*>([^<]+)</link>', block):
                link = clean_text(re.search(r'<link[^>]*>([^<]+)</link>', block).group(1))
            if not title or not link or not re.match(r'^https?://', link):
                continue
            pub = atag('updated') or atag('published')
            desc = atag('summary')
            if len(desc) > 160:
                desc = desc[:160] + '…'
            items.append({'title': title, 'link': link, 'time': pub, 'source': source_name,
                          'summary': desc, 'english': english})
            if len(items) >= limit:
                break
    if kw:
        items = [it for it in items if any(k in (it['title'] + ' ' + it.get('summary','')) for k in kw)]
    return items

def fetch_rss(url, source_name, limit, english=False, kw=None):
    try:
        xml = fetch(url)
        if not xml or ('<item' not in xml and '<entry' not in xml):
            return []
        return parse_rss(xml, source_name, limit, english, kw)
    except Exception:
        return []

# RSSHub 公共实例（按响应速度与可用性排序；rssforever/rsshub.app 不稳定，作为后备）
RSSHUB_INSTANCES = ('https://rsshub.woodland.cafe', 'https://rsshub.ktachibana.party',
                    'https://rsshub.rssforever.com', 'https://rsshub.app')

def fetch_rsshub(route, source_name, limit, english=False, kw=None):
    """并行尝试多个 RSSHub 实例，取最先成功的返回（任一实例稳定可达即成功）"""
    with ThreadPoolExecutor(max_workers=len(RSSHUB_INSTANCES)) as ex:
        futs = [ex.submit(fetch_rss, inst + route, source_name, limit, english, kw)
                for inst in RSSHUB_INSTANCES]
        for fut in as_completed(futs):
            try:
                items = fut.result()
                if items:
                    return items
            except Exception:
                continue
    return []

# ---------------- papers：PubMed E-utilities ----------------
DEFAULT_FIELDS = ['cardiology', 'immunotherapy', 'Hepatitis', 'Liver cancer']

def parse_pubmed_xml(xml):
    out = []
    for art in re.finditer(r'<PubmedArticle>([\s\S]*?)</PubmedArticle>', xml):
        block = art.group(1)
        def tag(n):
            mm = re.search(r'<%s[^>]*>([\s\S]*?)</%s>' % (n, n), block, re.I)
            return mm.group(1).strip() if mm else ''
        pmid = tag('PMID')
        title = clean_text(tag('ArticleTitle'))
        if not pmid or not title:
            continue
        # 摘要（可能带 Label 分段）
        abs_parts = re.findall(r'<AbstractText[^>]*>([\s\S]*?)</AbstractText>', block, re.I)
        abstract = ' '.join(clean_text(p) for p in abs_parts)
        # 期刊（XML 为嵌套标签，需按层级提取；开标签可能带属性）
        jm = re.search(r'<Journal[^>]*>([\s\S]*?)</Journal>', block, re.I)
        journal = ''
        if jm:
            tm = re.search(r'<Title[^>]*>([\s\S]*?)</Title>', jm.group(1), re.I)
            if tm:
                journal = clean_text(tm.group(1))
        if not journal:
            journal = clean_text(tag('Title'))
        # 年份：JournalIssue > PubDate > Year（或 MedlineDate）
        year = ''
        jjm = re.search(r'<JournalIssue[^>]*>([\s\S]*?)</JournalIssue>', block, re.I)
        if jjm:
            pdm = re.search(r'<PubDate[^>]*>([\s\S]*?)</PubDate>', jjm.group(1), re.I)
            if pdm:
                ym = re.search(r'<Year[^>]*>([^<]+)</Year>', pdm.group(1), re.I)
                if ym:
                    year = clean_text(ym.group(1))
        if not year:
            md = re.search(r'<MedlineDate>([^<]+)</MedlineDate>', block)
            if md:
                ym2 = re.match(r'\d{4}', clean_text(md.group(1)))
                year = ym2.group(0) if ym2 else ''
        if not year:
            dm = re.search(r'<ArticleDate[^>]*>([\s\S]*?)</ArticleDate>', block, re.I)
            if dm:
                ym3 = re.search(r'<Year[^>]*>([^<]+)</Year>', dm.group(1), re.I)
                if ym3:
                    year = clean_text(ym3.group(1))
        authors = []
        for am in re.finditer(r'<Author[^>]*>([\s\S]*?)</Author>', block, re.I):
            ab = am.group(1)
            ln = clean_text(re.search(r'<LastName>([\s\S]*?)</LastName>', ab).group(1)) if re.search(r'<LastName>', ab) else ''
            fn = clean_text(re.search(r'<ForeName>([\s\S]*?)</ForeName>', ab).group(1)) if re.search(r'<ForeName>', ab) else ''
            coll = clean_text(re.search(r'<CollectiveName>([\s\S]*?)</CollectiveName>', ab).group(1)) if re.search(r'<CollectiveName>', ab) else ''
            name = (fn + ' ' + ln).strip() or coll
            if name:
                authors.append(name)
        doi = ''
        dm = re.search(r"<ELocationID[^>]*EIdType=['\"]doi['\"][^>]*>([\s\S]*?)</ELocationID>", block, re.I)
        if dm:
            doi = clean_text(dm.group(1))
        if not doi:
            dm2 = re.search(r"<ArticleId[^>]*IdType=['\"]doi['\"][^>]*>([\s\S]*?)</ArticleId>", block, re.I)
            if dm2:
                doi = clean_text(dm2.group(1))
        out.append({'pmid': pmid, 'title': title, 'abstract': abstract, 'journal': journal,
                    'year': year, 'authors': authors, 'doi': doi, 'field': ''})
    return out

def esearch_ids(field):
    """取 PubMed 最新 PMID 列表。

    首选 E-utilities esearch（retmode=xml），该接口近期在服务端间歇性返回
    HTTP 500（同一 URL 时而 200 时而 500），因此失败时回退到 PubMed 网页
    搜索结果页解析 data-article-id，两者拿到的是同一套 PMID。
    """
    q = urllib.parse.quote(field)
    url = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&term=%s&retmax=5&sort=date&retmode=xml' % q
    for attempt in range(3):
        try:
            xml = fetch(url, 20)
            ids = re.findall(r'<Id>(\d+)</Id>', xml)
            if ids:
                return ids
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1))
    # 回退通道：PubMed 网页搜索（按日期排序），HTML 中 data-article-id 即 PMID
    try:
        html = fetch('https://pubmed.ncbi.nlm.nih.gov/?term=%s&sort=date&size=10' % q, 25)
        seen = []
        for pid in re.findall(r'data-article-id="(\d+)"', html):
            if pid not in seen:
                seen.append(pid)
        if seen:
            return seen[:5]
    except Exception:
        pass
    return []

def gen_papers(fields=None):
    fields = fields or DEFAULT_FIELDS
    id_field, order = {}, []
    for f in fields[:4]:
        for pid in esearch_ids(f):
            if pid not in id_field:
                id_field[pid] = f
                order.append(pid)
        time.sleep(1.2)  # 避免连续请求触发限流
    if not order:
        return {'items': [], 'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'fields': fields}
    id_list = order[:20]
    try:
        xml = fetch('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id=%s&retmode=xml' % ','.join(id_list), 25)
        parsed = parse_pubmed_xml(xml)
    except Exception:
        parsed = []
    by_id = {p['pmid']: p for p in parsed}
    items = []
    for pid in id_list:
        p = by_id.get(pid)
        if p:
            p['field'] = id_field.get(pid, '')
            p['link'] = 'https://pubmed.ncbi.nlm.nih.gov/%s/' % pid
            items.append(p)
    return {'items': items, 'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'fields': fields}

# ---------------- mednews ----------------
NEWS_FEEDS = [
    {'name': '央视网健康', 'route': '/cctv/health', 'limit': 8},
    {'name': '人民网健康', 'route': '/people/health', 'limit': 8},
    {'name': '澎湃新闻', 'route': '/thepaper/featured', 'limit': 6,
     'kw': ['健康', '医', '药', '病', '疫', '卫生', '医院', '治疗', '防控', '医保', '养生']},
    {'name': 'WHO 新闻', 'url': 'https://www.who.int/rss-feeds/news-english.xml', 'limit': 8, 'english': True},
    {'name': 'BBC Health', 'url': 'https://feeds.bbci.co.uk/news/health/rss.xml', 'limit': 6, 'english': True},
]

def gen_mednews(out_dir='data'):
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = []
        for f in NEWS_FEEDS:
            if f.get('route'):
                futs.append(ex.submit(fetch_rsshub, f['route'], f['name'], f['limit'],
                                      f.get('english', False), f.get('kw')))
            else:
                futs.append(ex.submit(fetch_rss, f['url'], f['name'], f['limit'],
                                      f.get('english', False), f.get('kw')))
        items = []
        for fut in futs:
            items.extend(fut.result() or [])
    # 去重
    seen, out = set(), []
    for it in items:
        lk = re.sub(r'^https?://', '', it['link']).rstrip('/').lower()
        if lk in seen:
            continue
        seen.add(lk)
        out.append(it)
    return {'items': out[:40], 'progress': gen_progress(out_dir),
            'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

# ---------------- 临床医讯进展栏目（疾病治疗 / 药物进展）：中文互联网医学资讯 ----------------
# 每日固定时间由 GitHub Actions 生成；客户端仅读取当日静态数据、不做实时抓取。
PROGRESS_NAV_WORDS = ['关于我们', '隐私', '下载', 'APP', '登录', '注册', '首页', '更多', '上一页',
                      '下一页', '订阅', '免责', '版权', '联系我们', '投稿', '返回', '专题', '视频',
                      '广告', '客户端', '医生站']
HTML_NEWS_BAD = ['about', 'privacy', 'login', 'register', 'javascript', 'void(0)', 'mailto:', '#',
                 'feedback', 'sitemap', 'help', 'wap']

def fetch_jsl(url, timeout=40):
    """加速乐(JS challenge, HTTP 521)站点：用 node 沙箱解 __jsl_clearance_s 后再取正文（健康报 jkb.com.cn 用）。"""
    solver = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'jsl_solver.js')
    try:
        out = subprocess.run(['node', solver, url], capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError('node 不可用，无法解加速乐 JS 挑战')
    except subprocess.TimeoutExpired:
        raise RuntimeError('jsl 挑战求解超时')
    if out.returncode == 0 and out.stdout:
        return out.stdout.decode('utf-8', 'ignore')
    msg = (out.stderr or b'').decode('utf-8', 'ignore').strip().splitlines()
    raise RuntimeError('jsl 挑战求解失败: %s' % (msg[-1] if msg else 'unknown'))

def fetch_html_news(url, source_name, limit, allow=None, deny=None, via=None):
    """抓取中文资讯首页，解析 <a href>标题</a>（过滤导航/广告，仅保留含中文标题的新闻链接）
    allow: 链接必须匹配的正则；deny: 标题命中即丢弃的关键词列表；via: 自定义抓取函数（反爬站点用）。"""
    html = via(url) if via else fetch(url, TIMEOUT)
    html = re.sub(r'<script[\s\S]*?</script>', ' ', html, flags=re.I)
    html = re.sub(r'<style[\s\S]*?</style>', ' ', html, flags=re.I)
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']{5,140})["\'][^>]*>([\s\S]{2,90}?)</a>', html, re.I):
        href, title = m.group(1), clean_text(m.group(2))
        if not href or not title or len(title) < 6:
            continue
        if title in seen:
            continue
        low_h = href.lower()
        if any(b in low_h for b in HTML_NEWS_BAD):
            continue
        if any(w in title for w in PROGRESS_NAV_WORDS):
            continue
        if deny and any(w in title for w in deny):
            continue
        if re.search(r'[\u4e00-\u9fff]', title) is None:
            continue
        link = urllib.parse.urljoin(url, href)
        if not re.match(r'^https?://', link):
            continue
        if allow and not re.search(allow, link):
            continue
        seen.add(title)
        out.append({'title': title, 'link': link, 'source': source_name,
                    'time': '', 'summary': '', 'english': False})
        if len(out) >= limit:
            break
    return out

PROGRESS_SOURCES = [
    # 健康报：政策/临床深度报道，URL 自带日期，时效可控（站点有加速乐 JS 挑战 521，用 node 沙箱解 cookie）
    {'name': '健康报', 'url': 'https://www.jkb.com.cn/', 'limit': 60, 'cat': 'kw', 'fetcher': fetch_jsl},
    # 央视网健康：官方媒体，URL 自带日期
    {'name': '央视网健康', 'url': 'https://jiankang.cctv.com/', 'limit': 60, 'cat': 'kw'},
    # 39健康网：临床与用药科普，首页混有历年归档，靠 URL 日期过滤
    {'name': '39健康网', 'url': 'https://www.39.net/', 'limit': 60, 'cat': 'kw',
     'deny': ['CACA40周年', '整合肿瘤学大会']},
    # 药智新闻：药品研发/注册/市场，仅取 archive 详情页，剔除会议与专题
    {'name': '药智新闻', 'url': 'https://news.yaozh.com/', 'limit': 60, 'cat': 'drug',
     'allow': r'/archive/\d+\.html$',
     'deny': ['3·15', '大会', '论坛', '峰会', '博览会', '榜单', '赛道', '招商', '会议']},
    # 梅斯医学：指南与临床研究，仅取文章/指南详情页
    {'name': '梅斯医学', 'url': 'https://www.medsci.cn/', 'limit': 60, 'cat': 'kw',
     'allow': r'/(article|guideline)/show_article\.do',
     'deny': ['PPT', 'App', 'APP', '新前沿', '工具体验', '课程']},
    # 中国医药报：药监/审批/产业，URL 带 2026-12-26 日期
    {'name': '中国医药报', 'url': 'https://www.cnpharm.com/', 'limit': 60, 'cat': 'drug',
     'allow': r'/c/\d{4}-\d{2}-\d{2}/\d+\.shtml$'},
    # 米内网：新药获批/市场格局，URL 带 20261228 时间戳
    {'name': '米内网', 'url': 'https://www.menet.com.cn/', 'limit': 60, 'cat': 'drug',
     'allow': r'/info/\d{6}/20\d{6}\d*_'},
    # 人民网健康：RSS 带发布时间，最稳定的一路
    {'name': '人民网健康', 'route': '/people/health', 'limit': 20, 'cat': 'kw'},
]
DISEASE_KW_CN = ['治疗', '疗法', '疾病', '患者', '肿瘤', '癌', '糖尿', '心血管', '心脏', '脑', '中风',
                 '感染', '疫苗', '手术', '预防', '康复', '血压', '心梗', '动脉', '筛查', '慢病', '肺',
                 '乙肝', '肾病', '胃', '骨科', '眼科', '妇产', '指南', '共识', '诊断', '临床']
DRUG_KW_CN = ['新药', '获批', '上市', '药品', '药物', '创新药', '仿制药', '临床', '试验', '制剂',
              '原料药', '注射液', 'glp-1', '司美格鲁肽', '研发', '药企', '医药', '生物', '原研',
              '三期', '靶向', '抗体', '疫苗获批', '医保', '集采', '适应症', '口服', '单抗']
# 只有命中“强药物特征”才归入药物进展，避免把中医药文旅、学院筹建等泛医药新闻混进来
DRUG_STRONG_CN = ['新药', '创新药', '获批', '上市许可', '临床试验', '临床研究', '靶向', '单抗', '抗体',
                  '疫苗', '医保目录', '医保谈判', '集采', '带量采购', '仿制药', '注射液', '适应症',
                  '药品监管', '药企', '原研', 'Ⅲ期', 'III期', '处方药', '药物研发', '药理', '制剂',
                  '原料药', '司美格鲁肽', 'GLP-1', 'ADC', 'PD-1', '双抗', '小分子', '缓释', '生物类似药']
PROGRESS_SKIP_CN = ['医械', '致敬', '盛典', '征文', '报名', '直播', '回放', '白皮书', '报告下载',
                    '招聘', '招商', '合作', '公告', '更名', '工商', '节能', '大会', '论坛', '峰会',
                    '年会', '邀您', '赴约', '博览会', '博物馆', '评选', '榜单', '招商会',
                    '测试', '抽奖', '优惠', '秒杀', '课程推荐',
                    '筹建', '共建', '帮扶', '研讨会', '蓝皮书', '编撰', '名单', '试点场景',
                    '座谈会', '培训班', '进修', '招聘会', '义诊',
                    '人事变动', '离职', '任命', '换帅', '高管']

PROGRESS_MAX_AGE_DAYS = 14   # 超过该天数的稿件不进榜（解决“来源陈旧”）
PROGRESS_PER_CAT = 15        # 每个子栏目目标条数
PROGRESS_PER_SRC_CAP = 7     # 单个来源在每个子栏目最多上榜条数（来源多样性）
PROGRESS_TITLE_MIN, PROGRESS_TITLE_MAX = 8, 58
PROGRESS_DATE_FETCH_CAP = 24  # 无日期链接最多回源抓多少个（控制耗时与限流风险）
PROGRESS_DATE_FETCH_PER_SRC = 10  # 单个源最多回源补多少条日期

_DATE_PATTERNS = [
    re.compile(r'/(20\d{2})/(\d{1,2})/(\d{1,2})/'),   # /2026/12/25/
    re.compile(r'/(20\d{2})-(\d{1,2})-(\d{1,2})/'),   # /2026-12-26/
    re.compile(r'/(20\d{2})(\d{2})(\d{2})\d*_'),      # /202612280913351335_
    re.compile(r'/(20\d{2})/(\d{2})(\d{2})/'),        # /2026/1229/
    re.compile(r'/(?<!\d)(2\d)(\d{2})(\d{2})/'),      # /261222/  /201221/
]

def _date_from_str(s):
    if not s:
        return None
    s = s.strip()
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).date()
    except Exception:
        return None

def progress_date(it):
    """优先取 RSS 发布时间，其次从链接里解析日期（多数中文健康站 URL 含日期）"""
    d = _date_from_str(it.get('time'))
    if d:
        return d
    url = it.get('link') or ''
    for pat in _DATE_PATTERNS:
        m = pat.search(url)
        if not m:
            continue
        y, mo, dy = m.group(1), m.group(2), m.group(3)
        if len(y) == 2:
            y = '20' + y
        try:
            d = datetime.date(int(y), int(mo), int(dy))
        except ValueError:
            continue
        if 2015 <= d.year <= datetime.date.today().year + 1:
            return d
    return None

def _title_key(t):
    return re.sub(r'[^\w\u4e00-\u9fff]+', '', (t or '').lower())[:26]

def _load_prev_progress(out_dir):
    try:
        with open(os.path.join(out_dir, 'mednews.json'), encoding='utf-8') as f:
            prog = (json.load(f) or {}).get('progress') or {}
        return prog if isinstance(prog, dict) else {}
    except Exception:
        return {}

_ARTICLE_DATE_RES = [
    re.compile(r'add_date\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(r'"publishedTime"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(r'article:published_time"\s+content="(\d{4}-\d{2}-\d{2})'),
    re.compile(r'publishTime\s*[:=]\s*"?(\d{4}-\d{2}-\d{2})'),
]

def fetch_article_date(url):
    """无日期链接回源取发布时间（只读正文头部，不做全文解析）"""
    try:
        head = fetch(url)
    except Exception:
        return None
    for rgx in _ARTICLE_DATE_RES:
        m = rgx.search(head)
        if m:
            return _date_from_str(m.group(1))
    return None

def gen_progress(out_dir='data'):
    """抓多源 -> 解析发布时间 -> 剔除超期 -> 跨日去重并做滚动窗口"""
    today = datetime.date.today()
    raw = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for f in PROGRESS_SOURCES:
            if f.get('route'):
                futs[ex.submit(fetch_rsshub, f['route'], f['name'], f['limit'])] = f
            else:
                futs[ex.submit(fetch_html_news, f['url'], f['name'], f['limit'],
                               f.get('allow'), f.get('deny'), f.get('fetcher'))] = f
        for fut in as_completed(futs):
            f = futs[fut]
            try:
                raw.append((f, fut.result() or []))
            except Exception as e:
                print('[warn] 进展源 %s 抓取失败: %s' % (f['name'], e), flush=True)

    # 第一轮：标题/关键词粗筛，收集缺日期的候选，回源补发布时间
    cand, undated, src_undated = [], [], {}
    for f, items in raw:
        for it in items:
            title = (it.get('title') or '').strip()
            if not (PROGRESS_TITLE_MIN <= len(title) <= PROGRESS_TITLE_MAX):
                continue
            low = title.lower()
            if any(k in low for k in PROGRESS_SKIP_CN):
                continue
            d = progress_date(it)
            if d is None:
                if src_undated.get(f['name'], 0) < PROGRESS_DATE_FETCH_PER_SRC:
                    src_undated[f['name']] = src_undated.get(f['name'], 0) + 1
                    undated.append((f, it, title, low))
            else:
                cand.append((f, it, title, low, d))
    if undated:
        with ThreadPoolExecutor(max_workers=4) as ex:
            targets = undated[:PROGRESS_DATE_FETCH_CAP]
            dates = list(ex.map(lambda x: fetch_article_date(x[1]['link']), targets))
        for (f, it, title, low), d in zip(targets, dates):
            if d:
                it['time'] = d.isoformat()
                cand.append((f, it, title, low, d))
        print('[progress] 回源补日期 %d/%d 条成功' % (sum(1 for d in dates if d), len(targets)), flush=True)

    fresh, seen_l, seen_t = [], set(), set()
    per_src = {}
    for f, it, title, low, d in cand:
        age = (today - d).days
        if age > PROGRESS_MAX_AGE_DAYS or age < -1:
            continue
        if any(k in low for k in DRUG_STRONG_CN):
            cat = 'drug'
        elif any(k in low for k in DISEASE_KW_CN):
            cat = 'disease'
        elif f.get('cat') == 'drug' and any(k in low for k in DRUG_KW_CN):
            cat = 'drug'
        else:
            continue
        lk = re.sub(r'^https?://', '', it['link']).rstrip('/').lower()
        tk = _title_key(title)
        if lk in seen_l or (tk and tk in seen_t):
            continue
        seen_l.add(lk)
        if tk:
            seen_t.add(tk)
        fresh.append({'title': title, 'link': it['link'], 'source': f['name'],
                      'time': d.isoformat(), 'summary': it.get('summary', ''),
                      'english': False, 'cat': cat,
                      'firstSeen': today.isoformat()})
        per_src[f['name']] = per_src.get(f['name'], 0) + 1
    print('[progress] 入池：' + '，'.join('%s %d 条' % (k, v) for k, v in per_src.items()), flush=True)

    # 补足：用上一版仍在时效窗口内、且今天没抓到的条目续上（滚动窗口，不重复计入）
    prev = _load_prev_progress(out_dir)
    for cat in ('disease', 'drug'):
        for it in (prev.get(cat) or []):
            title = (it.get('title') or '').strip()
            d = _date_from_str(it.get('time')) or _date_from_str(it.get('firstSeen'))
            if not title or d is None:
                continue
            if (today - d).days > PROGRESS_MAX_AGE_DAYS:
                continue
            lk = re.sub(r'^https?://', '', (it.get('link') or '')).rstrip('/').lower()
            tk = _title_key(title)
            if not lk or lk in seen_l or (tk and tk in seen_t):
                continue
            seen_l.add(lk)
            if tk:
                seen_t.add(tk)
            fresh.append({'title': title, 'link': it['link'], 'source': it.get('source', ''),
                          'time': d.isoformat(), 'summary': it.get('summary', ''),
                          'english': False, 'cat': cat,
                          'firstSeen': it.get('firstSeen') or d.isoformat()})

    out = {}
    for cat in ('disease', 'drug'):
        items = [x for x in fresh if x['cat'] == cat]
        items.sort(key=lambda x: (x['time'], x['firstSeen']), reverse=True)
        # 单来源封顶：避免某一站刷屏（如梅斯医学同一天十几条），让健康报/央视网等多源都能上榜
        picked, by_src = [], {}
        for x in items:
            sc = x.get('source') or ''
            if by_src.get(sc, 0) >= PROGRESS_PER_SRC_CAP:
                continue
            by_src[sc] = by_src.get(sc, 0) + 1
            picked.append(x)
            if len(picked) >= PROGRESS_PER_CAT:
                break
        if len(picked) < PROGRESS_PER_CAT:  # 不够再用被限流的条目补足
            have = {id(x) for x in picked}
            for x in items:
                if id(x) not in have:
                    picked.append(x)
                    if len(picked) >= PROGRESS_PER_CAT:
                        break
        out[cat] = picked
        cnt = {}
        for x in out[cat]:
            cnt[x.get('source') or ''] = cnt.get(x.get('source') or '', 0) + 1
        print('[progress] %s -> %d 条 %s' % (cat, len(out[cat]), cnt), flush=True)
    if not out['disease'] and not out['drug']:
        keep = {'disease': prev.get('disease') or [], 'drug': prev.get('drug') or []}
        if keep['disease'] or keep['drug']:
            print('[warn] progress 全部抓取为空，保留上次数据', flush=True)
            return keep
    return out

# ---------------- briefing ----------------
CCTV_FEEDS = [('/cctv/china', 9), ('/cctv/world', 8), ('/cctv/tech', 8)]
CD_SECTIONS = [('china', 8), ('world', 7), ('business', 6), ('culture', 5), ('opinion', 5)]
CD_RE = re.compile(r'<a[^>]+href="(?:https?:)?//www\.chinadaily\.com\.cn/a/(\d{4})(\d{2})/(\d{2})/(WS?[A-Za-z0-9_]+\.html)"[^>]*>([\s\S]*?)</a>', re.I)
GLOBAL_FEEDS = [
    ('BBC World', 'https://feeds.bbci.co.uk/news/world/rss.xml', 4),
    ('卫报国际', 'https://www.theguardian.com/world/rss', 4),
    ('BBC 科技', 'https://feeds.bbci.co.uk/news/technology/rss.xml', 3),
    ('卫报科技', 'https://www.theguardian.com/technology/rss', 3),
    ('BBC 商业', 'https://feeds.bbci.co.uk/news/business/rss.xml', 3),
    ('卫报商业', 'https://www.theguardian.com/uk/business/rss', 3),
    ('NPR 头条', 'https://feeds.npr.org/1001/rss.xml', 3),
    ('半岛电视台', 'https://www.aljazeera.com/xml/rss/all.xml', 3),
]

def fetch_chinadaily_section(sec, limit):
    try:
        h = fetch('https://www.chinadaily.com.cn/%s/' % sec, 16)
        m = {}
        for mm in CD_RE.finditer(h):
            link = 'https://www.chinadaily.com.cn/a/%s%s/%s/%s' % (mm.group(1), mm.group(2), mm.group(3), mm.group(4))
            title = clean_text(mm.group(5))
            if len(title) < 15 or re.match(r'^(Photo|Video|Infographic|Special|Gallery)', title, re.I):
                continue
            m.setdefault(link, {'title': title, 'link': link,
                                'time': '%s-%s-%sT00:00:00Z' % (mm.group(1), mm.group(2), mm.group(3)),
                                'source': 'China Daily', 'english': True})
        return list(m.values())[:limit]
    except Exception:
        return []

def gen_briefing():
    with ThreadPoolExecutor(max_workers=6) as ex:
        def build_cctv():
            items = []
            for route, lim in CCTV_FEEDS:
                items.extend(fetch_rsshub(route, '央视网', lim) or [])
            return {'id': 'cctv', 'label': '央视网', 'items': dedup(items)[:24]}
        def build_cd():
            futs = [ex.submit(fetch_chinadaily_section, s, l) for s, l in CD_SECTIONS]
            items = []
            for f in futs:
                items.extend(f.result() or [])
            return {'id': 'chinadaily', 'label': 'China Daily', 'items': dedup(items)[:24]}
        def build_thepaper():
            return {'id': 'thepaper', 'label': '澎湃新闻', 'items': dedup(fetch_rsshub('/thepaper/featured', '澎湃新闻', 24) or [])[:24]}
        def build_kr36():
            return {'id': 'kr36', 'label': '36氪', 'items': dedup(fetch_rsshub('/36kr/newsflashes', '36氪', 24) or [])[:24]}
        def build_global():
            items = []
            for name, url, lim in GLOBAL_FEEDS:
                for it in fetch_rss(url, name, lim, True) or []:
                    items.append(it)
            return {'id': 'global', 'label': '全球外网', 'items': dedup(items)[:24]}
        def build_pearvideo():
            return {'id': 'pearvideo', 'label': '梨视频', 'items': dedup(gen_pearvideo())[:24]}
        cats = [f.result() for f in [ex.submit(b) for b in (build_cctv, build_cd, build_thepaper, build_kr36, build_global, build_pearvideo)]]
    cats = [c for c in cats if c and c['items']]
    return {'categories': cats, 'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

# ---------------- 梨视频（简报：热门视频，点击跳转播放页） ----------------
PEAR_VIDEO_URLS = ['https://www.pearvideo.com/', 'https://www.pearvideo.com/category_1']
PEAR_A_RE = re.compile(r'<a[^>]+href="(video_\d+)"[^>]*>([\s\S]*?)</a>', re.I)
PEAR_TITLE_RE = re.compile(r'<div class="[^"]*title[^"]*"[^>]*>([\s\S]*?)</div>', re.I)

def parse_pearvideo_html(html_text):
    items = []
    for m in PEAR_A_RE.finditer(html_text):
        vid = m.group(1)
        inner = m.group(2)
        tm = PEAR_TITLE_RE.search(inner)
        title = clean_text(tm.group(1)) if tm else clean_text(inner)
        if not title:
            continue
        items.append({'title': title[:60], 'link': 'https://www.pearvideo.com/' + vid,
                      'source': '梨视频', 'type': 'video'})
    return items

def gen_pearvideo():
    items = []
    for url in PEAR_VIDEO_URLS:
        try:
            items.extend(parse_pearvideo_html(fetch(url)))
        except Exception as e:
            print('[warn] 梨视频 %s 抓取失败: %s' % (url, e), flush=True)
    return items

def dedup(items):
    seen_l, seen_t, out = set(), set(), []
    for it in items:
        if not it or not it.get('link') or not re.match(r'^https?://', it['link']):
            continue
        lk = re.sub(r'^https?://', '', it['link']).rstrip('/').lower()
        tt = re.sub(r'[^\w\u4e00-\u9fff]+', '', (it.get('titleCn') or it.get('title') or '').lower())[:40]
        if lk in seen_l or (tt and tt in seen_t):
            continue
        seen_l.add(lk)
        if tt:
            seen_t.add(tt)
        out.append(it)
    return out

# ---------------- 豆瓣书影音推荐（个人空间） ----------------
DOUBAN_ROUTES = [('/douban/movie/weekly', '电影', 8), ('/douban/book/latest', '书籍', 8)]

def parse_douban_xml(xml_text, kind, limit):
    items = []
    for m in re.finditer(r'<item>([\s\S]*?)</item>', xml_text):
        block = m.group(1)
        def get(tag):
            mm = re.search(r'<%s[^>]*>([\s\S]*?)</%s>' % (tag, tag), block, re.I)
            if not mm:
                return ''
            return re.sub(r'<[^>]+>', ' ', mm.group(1).replace('<![CDATA[', '').replace(']]>', '')).strip()
        name = html.unescape(get('title'))
        link = html.unescape(get('link'))
        desc = html.unescape(get('description'))
        if not name or not re.match(r'^https?://(movie|book)\.douban\.com/', link, re.I):
            continue
        rm = re.search(r'([\d.]+)\s*分', desc)
        rating = rm.group(1) if rm else ''
        comment = re.sub(r'^.*?影片信息[:：]', '', desc)
        comment = re.sub(r'标题[:：].*?标签[:：][^影]*?(?=影片信息|$)', '', comment).strip()
        if not comment:
            comment = re.sub(r'标题[:：].*?分', '', desc).strip()
        if len(comment) > 60:
            comment = comment[:60] + '…'
        items.append({'name': name, 'type': kind, 'rating': rating,
                      'comment': comment or '豆瓣推荐', 'doubanLink': link, 'source': link})
        if len(items) >= limit:
            break
    return items

def gen_douban():
    items = []
    for route, kind, lim in DOUBAN_ROUTES:
        xml = None
        for inst in ('https://rsshub.woodland.cafe', 'https://rsshub.ktachibana.party', 'https://rsshub.rssforever.com', 'https://rsshub.app'):
            try:
                xml = fetch(inst + route)
                if xml and ('<item' in xml or '<entry' in xml):
                    break
            except Exception:
                xml = None
        if xml:
            items.extend(parse_douban_xml(xml, kind, lim))
    return {'items': items, 'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

# ---------------- 文学经典（个人空间：每日诗词 + 散文，静态精选库） ----------------
# 池子需足够大（≥每日展示数 10），否则 dailyPick 每天全量显示、内容无法轮换。
# 链接策略（2026-10-13 定稿）：全部为原文详情页直链，无搜索页/推广页/百科。
#   诗词 -> 古诗文网详情页 https://www.gushiwen.cn/shiwenv_{id}.aspx （46 首，逐条 HTTP 200 + 标题核验通过）
#   散文 -> 可可诗词网详情页 https://www.kekeshici.com/sanwen/... （24 篇，逐条 HTTP 200 + 标题核验通过；
#            sanwen.net 在云环境不可达，kekeshici 为可访问的散文站替代，均含原文正文）
LIT_URL_MAP = {
    # ---- 诗词 46 首（古诗文网详情页直链） ----
    '静夜思': 'https://www.gushiwen.cn/shiwenv_c35a60c1a8e2.aspx',
    '登鹳雀楼': 'https://www.gushiwen.cn/shiwenv_c90ff9ea5a71.aspx',
    '相思': 'https://www.gushiwen.cn/shiwenv_f324eea45183.aspx',
    '鹿柴': 'https://www.gushiwen.cn/shiwenv_e9b1a8b4def0.aspx',
    '竹里馆': 'https://www.gushiwen.cn/shiwenv_4809b5e7a16a.aspx',
    '问刘十九': 'https://www.gushiwen.cn/shiwenv_d09fef17613b.aspx',
    '春晓': 'https://www.gushiwen.cn/shiwenv_ccee5691ba93.aspx',
    '江雪': 'https://www.gushiwen.cn/shiwenv_58313be2d918.aspx',
    '望庐山瀑布': 'https://www.gushiwen.cn/shiwenv_62802abab937.aspx',
    '黄鹤楼': 'https://www.gushiwen.cn/shiwenv_b0d3f72465ef.aspx',
    '送元二使安西': 'https://www.gushiwen.cn/shiwenv_12a2295aa76b.aspx',
    '九月九日忆山东兄弟': 'https://www.gushiwen.cn/shiwenv_d75a706935de.aspx',
    '游子吟': 'https://www.gushiwen.cn/shiwenv_161d06b0b556.aspx',
    '咏鹅': 'https://www.gushiwen.cn/shiwenv_eeb3869b6242.aspx',
    '回乡偶书': 'https://www.gushiwen.cn/shiwenv_f459f8ed8d23.aspx',
    '出塞': 'https://www.gushiwen.cn/shiwenv_b9e14c6e09aa.aspx',
    '凉州词': 'https://www.gushiwen.cn/shiwenv_9312f5349cd7.aspx',
    '枫桥夜泊': 'https://www.gushiwen.cn/shiwenv_6fb73f607ad3.aspx',
    '别董大': 'https://www.gushiwen.cn/shiwenv_4b3ccba01be6.aspx',
    '早发白帝城': 'https://www.gushiwen.cn/shiwenv_0f81015a040c.aspx',
    '望天门山': 'https://www.gushiwen.cn/shiwenv_97e6296bfb8d.aspx',
    '赠汪伦': 'https://www.gushiwen.cn/shiwenv_ca9eaf40a6ce.aspx',
    '独坐敬亭山': 'https://www.gushiwen.cn/shiwenv_1da5349ad9e4.aspx',
    '夜雨寄北': 'https://www.gushiwen.cn/shiwenv_e46c43d13b97.aspx',
    '嫦娥': 'https://www.gushiwen.cn/shiwenv_caef25db347c.aspx',
    '乌衣巷': 'https://www.gushiwen.cn/shiwenv_8b671db8c10d.aspx',
    '泊秦淮': 'https://www.gushiwen.cn/shiwenv_8e8011f614fb.aspx',
    '山行': 'https://www.gushiwen.cn/shiwenv_3c36881bd247.aspx',
    '清明': 'https://www.gushiwen.cn/shiwenv_d3e3283daac5.aspx',
    '江南春': 'https://www.gushiwen.cn/shiwenv_33cbdb2cf9b3.aspx',
    '赤壁': 'https://www.gushiwen.cn/shiwenv_3fb397218a1e.aspx',
    '过故人庄': 'https://www.gushiwen.cn/shiwenv_4a0d548bebb3.aspx',
    '望岳': 'https://www.gushiwen.cn/shiwenv_efec283b31e0.aspx',
    '水调歌头·明月几时有': 'https://www.gushiwen.cn/shiwenv_632c5beb84eb.aspx',
    '念奴娇·赤壁怀古': 'https://www.gushiwen.cn/shiwenv_5fb51378286c.aspx',
    '江城子·密州出猎': 'https://www.gushiwen.cn/shiwenv_85b8792a66ac.aspx',
    '卜算子·咏梅': 'https://www.gushiwen.cn/shiwenv_2523dc7baa84.aspx',
    '青玉案·元夕': 'https://www.gushiwen.cn/shiwenv_51aa3a553057.aspx',
    '将进酒': 'https://www.gushiwen.cn/shiwenv_ee16df5673bc.aspx',
    '登高': 'https://www.gushiwen.cn/shiwenv_eeb217f8cb2d.aspx',
    '春望': 'https://www.gushiwen.cn/shiwenv_89d3a63c6d7f.aspx',
    '蜀道难': 'https://www.gushiwen.cn/shiwenv_d59ec5d6c91c.aspx',
    '行路难·其一': 'https://www.gushiwen.cn/shiwenv_870828ca8aaa.aspx',
    '梦游天姥吟留别': 'https://www.gushiwen.cn/shiwenv_05e2f6fc757c.aspx',
    '茅屋为秋风所破歌': 'https://www.gushiwen.cn/shiwenv_8e9ecc95d6a4.aspx',
    '蜀相': 'https://www.gushiwen.cn/shiwenv_625762a4b089.aspx',
    # ---- 散文 24 篇（可可诗词网详情页直链） ----
    '背影': 'https://www.kekeshici.com/sanwen/sanwenshangxi/5947.html',
    '荷塘月色': 'https://www.kekeshici.com/sanwen/sanwenshangxi/10618.html',
    '匆匆': 'https://www.kekeshici.com/sanwen/sanwenshangxi/6623.html',
    '春': 'https://www.kekeshici.com/sanwen/sanwenshangxi/6625.html',
    '绿': 'https://www.kekeshici.com/sanwen/sanwenshangxi/4389.html',
    '桨声灯影里的秦淮河': 'https://www.kekeshici.com/sanwen/sanwenshangxi/11634.html',
    '冬天': 'https://www.kekeshici.com/sanwen/zhuziqing/278398.html',
    '从百草园到三味书屋': 'https://www.kekeshici.com/sanwen/sanwenshangxi/6619.html',
    '济南的冬天': 'https://www.kekeshici.com/sanwen/mingpian/11636.html',
    '闲情': 'https://www.kekeshici.com/sanwen/mingpian/34652.html',
    '寄小读者': 'https://www.kekeshici.com/sanwen/sanwenshangxi/4275.html',
    '雅舍': 'https://www.kekeshici.com/sanwen/mingpian/34663.html',
    '白杨礼赞': 'https://www.kekeshici.com/sanwen/sanwenshangxi/5946.html',
    '故都的秋': 'https://www.kekeshici.com/sanwen/sanwenshangxi/10212.html',
    '落花生': 'https://www.kekeshici.com/sanwen/sanwenshangxi/16926.html',
    '荔枝蜜': 'https://www.kekeshici.com/sanwen/mingpian/34831.html',
    '阿长与《山海经》': 'https://www.kekeshici.com/sanwen/sanwenshangxi/5020.html',
    '灯下漫笔': 'https://www.kekeshici.com/sanwen/sanwenshangxi/8310.html',
    '北京的茶食': 'https://www.kekeshici.com/sanwen/sanwenshangxi/5942.html',
    '想北平': 'https://www.kekeshici.com/sanwen/sanwenshangxi/4699.html',
    '我的母亲': 'https://www.kekeshici.com/sanwen/sanwenshangxi/3520.html',
    '窗': 'https://www.kekeshici.com/sanwen/sanwenshangxi/8018.html',
    '桃源与沅州': 'https://www.kekeshici.com/sanwen/sanwenshangxi/4527.html',
    '乌篷船': 'https://www.kekeshici.com/sanwen/sanwenshangxi/3516.html',
}

LIT_POEMS = [
    ('静夜思', '唐'), ('登鹳雀楼', '唐'), ('相思', '唐'), ('鹿柴', '唐'), ('竹里馆', '唐'),
    ('问刘十九', '唐'), ('春晓', '唐'), ('江雪', '唐'), ('望庐山瀑布', '唐'), ('黄鹤楼', '唐'),
    ('送元二使安西', '唐'), ('九月九日忆山东兄弟', '唐'), ('游子吟', '唐'),
    ('咏鹅', '唐'), ('回乡偶书', '唐'), ('出塞', '唐'), ('凉州词', '唐'), ('枫桥夜泊', '唐'),
    ('别董大', '唐'), ('早发白帝城', '唐'), ('望天门山', '唐'), ('赠汪伦', '唐'), ('独坐敬亭山', '唐'),
    ('夜雨寄北', '唐'), ('嫦娥', '唐'), ('乌衣巷', '唐'), ('泊秦淮', '唐'), ('山行', '唐'),
    ('清明', '唐'), ('江南春', '唐'), ('赤壁', '唐'), ('过故人庄', '唐'), ('望岳', '唐'),
    ('水调歌头·明月几时有', '宋'), ('念奴娇·赤壁怀古', '宋'), ('江城子·密州出猎', '宋'),
    ('卜算子·咏梅', '宋'), ('青玉案·元夕', '宋'),
    ('将进酒', '唐'), ('登高', '唐'), ('春望', '唐'), ('蜀道难', '唐'), ('行路难·其一', '唐'),
    ('梦游天姥吟留别', '唐'), ('茅屋为秋风所破歌', '唐'), ('蜀相', '唐'),
]
LIT_ESSAYS = [
    ('背影', '朱自清'), ('荷塘月色', '朱自清'), ('匆匆', '朱自清'), ('春', '朱自清'),
    ('绿', '朱自清'), ('桨声灯影里的秦淮河', '朱自清'), ('冬天', '朱自清'),
    ('从百草园到三味书屋', '鲁迅'), ('济南的冬天', '老舍'), ('闲情', '冰心'),
    ('寄小读者', '冰心'), ('雅舍', '梁实秋'), ('白杨礼赞', '茅盾'), ('故都的秋', '郁达夫'),
    ('落花生', '许地山'), ('荔枝蜜', '杨朔'), ('阿长与《山海经》', '鲁迅'),
    ('灯下漫笔', '鲁迅'), ('北京的茶食', '周作人'), ('想北平', '老舍'),
    ('我的母亲', '胡适'), ('窗', '钱钟书'), ('桃源与沅州', '沈从文'), ('乌篷船', '周作人'),
]
LIT_STATIC = {
    'poems': [{'title': t, 'dynasty': d, 'url': LIT_URL_MAP[t]} for t, d in LIT_POEMS],
    'essays': [{'title': t, 'author': a, 'url': LIT_URL_MAP[t]} for t, a in LIT_ESSAYS],
}

# ---------------- 文学经典：多源诗词库 + 每日轮换（2026-12-29 重构） ----------------
# 旧实现：literature.json 里永远只有 46 首诗词，全部来自古诗文网一个站点，内容写死在脚本里，
#         前端 dailyPick 从固定 46 首里按日期随机取 10 首 —— 池子太小，天天大面积重复，且从不增长。
# 新实现：服务端每天从古诗文网列表页 + 可可诗词网（唐诗库/三百首典藏）抓取新诗入池，
#         滚动维护一个最多 LIT_POOL_CAP 首的诗词库，并按“近 N 天已展示过的不再出、多来源轮流上”的
#         规则挑出当日 10 首写入 today.poems；客户端优先展示 today.poems。
LIT_DAILY_N = 10
LIT_POOL_CAP = 900
LIT_AVOID_DAYS = 21        # 动态池：21 天内展示过的不再展示
LIT_CLASSIC_AVOID_DAYS = 9  # 经典精选仅 46 首，缩短回避窗口（约 11 天一轮）
LIT_HISTORY_DAYS = 50
LIT_GW_PAGES = 8           # 古诗文网每日抽 8 个列表页（每页约 10 首）
LIT_KK_PAGES = 3           # 可可诗词网每日抽 3 个唐诗列表页（每页约 15 首）

_LIT_GW_LIST = 'https://www.gushiwen.cn/shiwens/default.aspx?page=%d&tstr=&astr=&cstr=&xstr='
_LIT_GW_HOME = 'https://www.gushiwen.cn/'
_LIT_KK_LIST = 'https://www.kekeshici.com/niandai/tangdai/list_8_%d.html'

_LIT_DYNASTY_ALIAS = {'唐代': '唐', '宋代': '宋', '南北朝': '南北朝', '金朝': '金', '金代': '金',
                      '两汉': '汉', '汉代': '汉', '先秦': '先秦', '元代': '元', '明代': '明',
                      '清代': '清', '五代': '五代', '隋代': '隋', '魏晋': '魏晋', '秦代': '秦',
                      '近代': '近现代', '现代': '近现代', '唐': '唐', '宋': '宋', '元': '元',
                      '明': '明', '清': '清', '汉': '汉', '隋': '隋', '金': '金'}
_LIT_KK_DYNASTY = {'tangdai': '唐', 'songdai': '宋', 'yuandai': '元', 'mingdai': '明',
                   'qingdai': '清', 'xianqin': '先秦', 'handai': '汉', 'weijin': '魏晋',
                   'nanbeichao': '南北朝', 'suidai': '隋'}
# 命中即判为文言/史传/赋赞（不是诗或词），不收
_LIT_BAD_SUFFIX = re.compile(r'(赞|记|序|表|疏|碑|铭|赋|论|说|传|诏|策|檄|祭文|世家|本纪|列传)$')
_LIT_BAD_WORD = re.compile(r'(节选|列传|世家|本纪|易箦|并序|自序|后序|外传|自传|颂)')

def fetch_text(url, timeout=TIMEOUT, encodings=('utf-8', 'gb18030')):
    """抓取网页并按候选编码解码（可可诗词网为 GBK）"""
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        raw = r.read()
    for enc in encodings:
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode('utf-8', 'ignore')

def _lit_clean_title(t):
    t = html.unescape(t or '')
    t = re.sub(r'<[^>]+>', '', t)
    return re.sub(r'\s+', ' ', t).strip().strip('《》').strip()

def _lit_dynasty(d):
    d = (d or '').strip()
    return _LIT_DYNASTY_ALIAS.get(d, '')

def _lit_accept(title, dynasty, content='', author=''):
    """过滤文言/史传/赋赞与异常标题，只留可读的诗词"""
    if not (2 <= len(title) <= 24) or not dynasty:
        return False
    if re.search(r'[《》<>〈〉]', title):
        return False
    if re.search(r'[《》<>〈〉]', author or ''):
        return False
    if (author or '').strip() in ('其他', '不详', '未知', '无'):
        return False
    if re.search(r'其[一二三四五六七八九十]$', title) or '【' in title:
        return False
    if _LIT_BAD_WORD.search(title) or _LIT_BAD_SUFFIX.search(title):
        return False
    if content:
        c = content.strip()
        if len(c) > 150 or c.count('也') >= 4 or '曰' in c:
            return False
    return True

_LIT_TA_RE = re.compile(r'<textarea[^>]*id="txtare\d+"[^>]*>([\s\S]*?)</textarea>')
_LIT_GW_ITEM = re.compile(r'^(.*?)——\s*([^·—《]+?)\s*·\s*(.+?)\s*《(.+?)》\s*(https?://\S+)')
_LIT_KK_ITEM = re.compile(r'<a href="(/niandai/tangdai/[a-z]+/\d+\.html)"[^>]*>([^<]+)</a>\s*<span>·</span>\s*<a href=\'[^\']+\'>([^<]+)</a>')

def _lit_parse_gushiwen_html(h):
    out = []
    for t in _LIT_TA_RE.findall(h):
        s = html.unescape(t).strip().replace('\n', ' ')
        m = _LIT_GW_ITEM.match(s)
        if not m:
            continue
        content, dyn, author, title, url = m.groups()
        title = _lit_clean_title(title)
        dyn = _lit_dynasty(dyn)
        if _lit_accept(title, dyn, content, author):
            out.append({'title': title, 'dynasty': dyn, 'author': author.strip(),
                        'url': url.strip(), 'source': '古诗文网'})
    return out

def _lit_fetch_gushiwen(rng):
    out = []
    pages = rng.sample(range(1, 1500), LIT_GW_PAGES)
    for p in pages:
        try:
            out.extend(_lit_parse_gushiwen_html(fetch(_LIT_GW_LIST % p, 20)))
        except Exception as e:
            print('[warn] 诗词源 古诗文网 page %d 失败: %s' % (p, e), flush=True)
    try:
        out.extend(_lit_parse_gushiwen_html(fetch(_LIT_GW_HOME, 20)))
    except Exception as e:
        print('[warn] 诗词源 古诗文网 首页失败: %s' % e, flush=True)
    return out

_LIT_KK300_SECTIONS = [('tangshi300', '唐'), ('songci300', '宋'), ('songshi300', '宋')]

def _lit_fetch_kekeshi300(rng):
    """可可诗词网 唐诗三百首 / 宋词三百首 / 宋诗三百首（每日抽 2 个分卷 × 2 页）"""
    out = []
    for sec, dyn in rng.sample(_LIT_KK300_SECTIONS, 2):
        base = 'https://www.kekeshici.com/%s/' % sec
        try:
            h0 = fetch_text(base, 25)
        except Exception as e:
            print('[warn] 诗词源 可可三百首 %s 失败: %s' % (sec, e), flush=True)
            continue
        pages = [h0]
        m = re.search(r'list_(\d+)_2\.html', h0)
        if m:
            pid = m.group(1)
            for pg in rng.sample(range(2, 22), 2):
                try:
                    pages.append(fetch_text('https://www.kekeshici.com/%s/list_%s_%d.html' % (sec, pid, pg), 25))
                except Exception as e:
                    print('[warn] 诗词源 可可三百首 %s p%d 失败: %s' % (sec, pg, e), flush=True)
        for h in pages:
            for path, txt, tail in re.findall(r'<h4><a href="([^"]+\.html)"\s*>([^<]+)</a>([\s\S]{0,200}?)</h4>', h):
                txt = html.unescape(re.sub(r'<[^>]+>', '', txt)).strip().rstrip('鉴赏').strip()
                mt = re.search(r'《(.+?)》', txt)
                if not mt:
                    continue
                title = _lit_clean_title(mt.group(1))
                if not title:
                    continue
                author = txt.split('《')[0].strip()
                if not author:
                    ma = re.search(r"<span>·</span>\s*<a[^>]*>([^<]+)</a>", tail)
                    author = ma.group(1).strip() if ma else ''
                if _lit_accept(title, dyn, '', author):
                    out.append({'title': title, 'dynasty': dyn, 'author': author,
                                'url': 'https://www.kekeshici.com' + path, 'source': '可可诗词·三百首'})
    return out

def _lit_fetch_kekeshici(rng):
    out = []
    pages = rng.sample(range(1, 46), LIT_KK_PAGES)
    for p in pages:
        try:
            h = fetch_text(_LIT_KK_LIST % p, 25)
        except Exception as e:
            print('[warn] 诗词源 可可诗词网 page %d 失败: %s' % (p, e), flush=True)
            continue
        for path, title, author in _LIT_KK_ITEM.findall(h):
            title = _lit_clean_title(title)
            seg = path.split('/')
            dyn = _LIT_KK_DYNASTY.get(seg[2] if len(seg) > 2 else '', '')
            if _lit_accept(title, dyn, '', author):
                out.append({'title': title, 'dynasty': dyn, 'author': author.strip(),
                            'url': 'https://www.kekeshici.com' + path, 'source': '可可诗词网'})
    return out

_LIT_SOURCE_ORDER = ['古诗文网', '可可诗词·三百首', '可可诗词网', '经典精选']

# ---- 近现代散文：可可诗词网「散文」各栏目（名篇/精选/赏析/杂文/学生散文/朱自清） ----
# 2026-12-29：旧实现 essays 直接返回写死的 24 篇静态列表，从不抓取、永不更新；
# 现改为抓取各散文栏目列表页入池（池上限 500），沿用「池子 + shownEssays 历史」每日轮流出 10 篇。
LIT_ESSAY_DAILY_N = 10
LIT_ESSAY_POOL_CAP = 500
LIT_ESSAY_AVOID_DAYS = 30
LIT_ESSAY_HISTORY_DAYS = 90
_LIT_ESSAY_SUBS = [
    ('mingpian', '散文名篇', 492),
    ('sanwenjingxuan', '散文精选', 505),
    ('sanwenshangxi', '散文赏析', 491),
    ('zawenjs', '杂文鉴赏', 950),
    ('xueshengshiwen', '学生散文', 720),
    ('zhuziqing', '朱自清散文', 977),
]
_LIT_ESSAY_SRC_ORDER = ['经典精选', '散文名篇', '散文精选', '散文赏析', '杂文鉴赏', '学生散文', '朱自清散文']
_LIT_ESSAY_BAD = ('赏析', '读后感', '阅读', '主旨', '节选', '序言', '（上）', '（下）', '(上)', '(下)')
_LIT_ESSAY_BAD_AUTHOR = ('百家讲坛', '我看', '北方人', '南方人', '散文', '杂文', '诗词', '古诗', '唐诗', '宋词', '美文', '阅读', '文学', '经典', '名篇', '精选', '赏析', '原创', '作者')
_LIT_ESSAY_BAD_TITLE = ('我看', '百家讲坛', '北方人', '南方人', '散文赏析', '散文精选', '散文名篇', '杂文鉴赏', '学生散文', '朱自清散文')

def _essay_clean(t):
    t = html.unescape(t or '')
    t = re.sub(r'<[^>]+>', '', t)
    return re.sub(r'\s+', ' ', t).strip()

def _lit_essay_accept(title, author=''):
    if not title or not (2 <= len(title) <= 26):
        return False
    if re.search(r'[《》〈〉<>]', title):
        return False
    if any(w in title for w in _LIT_ESSAY_BAD):
        return False
    if title in _LIT_ESSAY_BAD_TITLE:
        return False
    if author and (len(author) > 8 or len(author) < 2 or re.search(r'[《》〈〉0-9a-zA-Z|]', author)):
        return False
    return True

def _lit_essay_parse(raw):
    """列表标题 -> (标题, 作者)。兼容三类写法：「标题　作者」「作者《标题》赏析」「（作者）《标题》」"""
    t = _essay_clean(raw)
    if not t:
        return None
    t = t.split('阅读|')[0].strip()
    author, title = '', t
    m = re.match(r'^[（(]([^）)]{1,10})[）)]\s*《(.+?)》', t)
    if m:
        author, title = m.group(1), m.group(2)
    else:
        m = re.match(r'^(.{1,10}?)《(.+?)》\s*(?:赏析[一二三四五六七八九十\d]*)?$', t)
        if m and not re.search(r'[，。！？、]', m.group(1)):
            author, title = m.group(1), m.group(2)
        else:
            m = re.match(r'^(.+?)[\u3000\s]+([\u4e00-\u9fff·]{2,6})$', t)
            if m:
                title, author = m.group(1), m.group(2)
            else:
                title = re.sub(r'\s*(?:赏析[一二三四五六七八九十\d]*)$', '', t)
    author = re.sub(r'\s+', '', author or '')
    if author in ('佚名', '未知', '不详', '无'):
        author = ''
    if any(w in author for w in _LIT_ESSAY_BAD_AUTHOR):
        author = ''
    title = re.sub(r'[（(]\s*节选\s*[）)]', '', title).strip()
    title = re.sub(r'\s*节选$', '', title).strip()
    if not _lit_essay_accept(title, author):
        return None
    return title, author

def _lit_essay_parse_html(h, sec_name):
    out, seen = [], set()
    for path, raw in re.findall(r'href="(/sanwen/[a-z]+/\d+\.html)"[^>]*>([\s\S]{2,80}?)</a>', h):
        raw = _essay_clean(raw)
        if not raw or raw in seen:
            continue
        seen.add(raw)
        r = _lit_essay_parse(raw)
        if not r:
            continue
        title, author = r
        out.append({'title': title, 'author': author, 'url': 'https://www.kekeshici.com' + path,
                    'source': sec_name})
    return out

def _lit_fetch_essays(rng):
    out = []
    for sec, name, pid in _LIT_ESSAY_SUBS:
        base = 'https://www.kekeshici.com/sanwen/%s/' % sec
        try:
            h0 = fetch_text(base, 25)
        except Exception as e:
            print('[warn] 散文源 %s 栏目页失败: %s' % (name, e), flush=True)
            continue
        out.extend(_lit_essay_parse_html(h0, name))
        mx = [int(x) for x in re.findall(r'list_%d_(\d+)\.html' % pid, h0)]
        if mx:
            pg = rng.randint(2, max(2, max(mx)))
            try:
                h1 = fetch_text('https://www.kekeshici.com/sanwen/%s/list_%d_%d.html' % (sec, pid, pg), 25)
                out.extend(_lit_essay_parse_html(h1, name))
            except Exception as e:
                print('[warn] 散文源 %s 第%d页失败: %s' % (name, pg, e), flush=True)
    return out

def _lit_key(it):
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', (it.get('title', '') + '|' + it.get('author', '')).lower())

def gen_literature(out_dir='data'):
    today = datetime.date.today()
    rng = random.Random('mednotes-lit-' + today.isoformat())
    prev = {}
    try:
        with open(os.path.join(out_dir, 'literature.json'), encoding='utf-8') as f:
            prev = json.load(f) or {}
    except Exception:
        prev = {}

    # 1) 以已有池为底（含用户已看到的全部条目），再并入今天抓到的新诗
    pool, seen_url, seen_key, anon = [], set(), set(), {}
    def _tk(title, dynasty):
        return re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', (title + '|' + (dynasty or '')).lower())
    def _push(it):
        url = (it.get('url') or '').strip()
        title = _lit_clean_title(it.get('title'))
        if not url or not title:
            return False
        lk = url.rstrip('/').lower()
        author = (it.get('author') or '').strip()
        dynasty = it.get('dynasty') or ''
        k = _lit_key({'title': title, 'author': author})
        if lk in seen_url or (k and k in seen_key):
            return False
        tk = _tk(title, dynasty)
        if tk in anon:
            # 同名同朝条目重复：若新条目带作者、旧条目缺作者，则回填作者
            if author and not anon[tk]['author']:
                anon[tk]['author'] = author
            return False
        seen_url.add(lk)
        if k:
            seen_key.add(k)
        rec = {'title': title, 'dynasty': dynasty, 'author': author,
               'url': url, 'source': it.get('source') or '古诗文网',
               'firstSeen': it.get('firstSeen') or today.isoformat()}
        if not author:
            anon[tk] = rec
        pool.append(rec)
        return True

    classic_urls = {it['url'].rstrip('/').lower() for it in LIT_STATIC['poems']}
    for it in (prev.get('poems') or []):
        if it.get('source') == '诗词文集录':
            continue  # 该源多为释家偈颂、同名重复，整改时清退
        src = it.get('source') or ('经典精选' if (it.get('url') or '').rstrip('/').lower() in classic_urls else '古诗文网')
        _push({**it, 'source': src})
    # 经典精选（静态 46 首）：固定以 '经典精选' 来源入库
    for it in LIT_STATIC['poems']:
        _push({'title': it['title'], 'dynasty': it.get('dynasty', ''), 'author': it.get('author', ''),
               'url': it['url'], 'source': '经典精选', 'firstSeen': '2026-01-01'})

    fresh, essay_fresh = [], []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_lit_fetch_gushiwen, rng), ex.submit(_lit_fetch_kekeshi300, rng),
                ex.submit(_lit_fetch_kekeshici, rng)]
        efut = ex.submit(_lit_fetch_essays, rng)
        for fut in futs:
            try:
                fresh.extend(fut.result() or [])
            except Exception as e:
                print('[warn] 诗词库抓取失败: %s' % e, flush=True)
        try:
            essay_fresh = efut.result() or []
        except Exception as e:
            print('[warn] 散文库抓取失败: %s' % e, flush=True)

    rng.shuffle(fresh)
    added = sum(1 for it in fresh if _push(it))

    # 2) 池子封顶：优先淘汰最老的动态条目（经典精选永久保留）
    if len(pool) > LIT_POOL_CAP:
        classics = [p for p in pool if p['source'] == '经典精选']
        dyn = sorted([p for p in pool if p['source'] != '经典精选'], key=lambda x: x.get('firstSeen', ''), reverse=True)
        pool = classics + dyn[:max(0, LIT_POOL_CAP - len(classics))]

    # 3) 已展示历史：近 N 天出现过的 url 不再出（经典精选用更短的回避窗口）
    hist = prev.get('shown') if isinstance(prev.get('shown'), dict) else {}
    hist = {d: v for d, v in hist.items() if isinstance(v, list)}
    def _recent_urls(days):
        cut = (today - datetime.timedelta(days=days)).isoformat()
        s = set()
        for d, urls in hist.items():
            if d >= cut:
                s.update(u.rstrip('/').lower() for u in urls)
        return s
    recent_dyn = _recent_urls(LIT_AVOID_DAYS)
    recent_cls = _recent_urls(LIT_CLASSIC_AVOID_DAYS)

    def _is_recent(p):
        lk = p['url'].rstrip('/').lower()
        return lk in (recent_cls if p['source'] == '经典精选' else recent_dyn)

    # 4) 当日 10 首：按来源轮流取（古诗文网 / 可可诗词·三百首 / 可可诗词网 / 经典精选），
    #    同一来源内随机，优先取没过期的；不足时放宽为“最久没展示过”的
    groups = {}
    for p in pool:
        if not _is_recent(p):
            groups.setdefault(p['source'], []).append(p)
    for g in groups.values():
        rng.shuffle(g)
    last_shown = {}
    for d, urls in hist.items():
        for u in urls:
            lk = u.rstrip('/').lower()
            if lk not in last_shown or d > last_shown[lk]:
                last_shown[lk] = d

    today_pick, picked, used_authors = [], set(), set()
    while len(today_pick) < LIT_DAILY_N:
        progressed = False
        for src in _LIT_SOURCE_ORDER:
            if len(today_pick) >= LIT_DAILY_N:
                break
            g = groups.get(src) or []
            while g:
                p = g.pop(0)
                if p['url'] in picked:
                    continue
                a = (p.get('author') or '').strip()
                if a and a in used_authors:   # 同一作者一天只出一首，避免某位诗人刷屏
                    continue
                today_pick.append(p); picked.add(p['url']); progressed = True
                if a:
                    used_authors.add(a)
                break
        if not progressed:
            break
    if len(today_pick) < LIT_DAILY_N:
        # 兜底：按最久未展示排序补齐
        rest = [p for p in pool if p['url'] not in picked]
        rest.sort(key=lambda p: last_shown.get(p['url'].rstrip('/').lower(), ''))
        today_pick.extend(rest[:LIT_DAILY_N - len(today_pick)])
    today_pick = today_pick[:LIT_DAILY_N]

    # 5) 更新展示历史（只保留近 LIT_HISTORY_DAYS 天）
    hist[today.isoformat()] = [p['url'] for p in today_pick]
    cut = (today - datetime.timedelta(days=LIT_HISTORY_DAYS)).isoformat()
    hist = {d: v for d, v in hist.items() if d >= cut}

    from collections import Counter
    stats = dict(Counter(p['source'] for p in pool))
    print('[literature] 诗词池 %d 首（%s），今日新入 %d 首，本轮新抓 %d 首；今日选 %d 首：%s' % (
        len(pool), '，'.join('%s %d' % (k, v) for k, v in stats.items()), added, len(fresh),
        len(today_pick), '，'.join('%s %d' % (k, v) for k, v in Counter(p['source'] for p in today_pick).items())), flush=True)

    # 5b) 近现代散文：与诗词独立的池子 + 每日 10 篇轮换
    epool, e_url, e_key = [], set(), set()
    def _epush(it, fs=None):
        url = (it.get('url') or '').strip()
        title = (it.get('title') or '').strip()
        author = (it.get('author') or '').strip()
        if not url or not title:
            return False
        lk = url.rstrip('/').lower()
        k = _lit_key({'title': title, 'author': author})
        if lk in e_url or (k and k in e_key):
            return False
        e_url.add(lk)
        if k:
            e_key.add(k)
        epool.append({'title': title, 'author': author, 'url': url,
                      'source': it.get('source') or '经典精选',
                      'firstSeen': it.get('firstSeen') or fs or today.isoformat()})
        return True
    for it in (prev.get('essays') or []):
        _epush({'title': it.get('title'), 'author': it.get('author'), 'url': it.get('url'),
                'source': it.get('source') or '经典精选',
                'firstSeen': it.get('firstSeen') or '2026-01-01'})
    for it in LIT_STATIC['essays']:
        _epush({'title': it['title'], 'author': it.get('author', ''), 'url': it['url'],
                'source': '经典精选', 'firstSeen': '2026-01-01'})
    rng.shuffle(essay_fresh)
    eadd = sum(1 for it in essay_fresh if _epush(it))
    if len(epool) > LIT_ESSAY_POOL_CAP:
        ecls = [p for p in epool if p['source'] == '经典精选']
        edyn = sorted([p for p in epool if p['source'] != '经典精选'], key=lambda x: x.get('firstSeen', ''), reverse=True)
        epool = ecls + edyn[:max(0, LIT_ESSAY_POOL_CAP - len(ecls))]
    ehist = prev.get('shownEssays') if isinstance(prev.get('shownEssays'), dict) else {}
    ehist = {d: v for d, v in ehist.items() if isinstance(v, list)}
    ecut_dyn = (today - datetime.timedelta(days=LIT_ESSAY_AVOID_DAYS)).isoformat()
    ecut_cls = (today - datetime.timedelta(days=LIT_CLASSIC_AVOID_DAYS)).isoformat()
    erecent_dyn, erecent_cls = set(), set()
    for d, urls in ehist.items():
        us = [u.rstrip('/').lower() for u in urls]
        if d >= ecut_dyn:
            erecent_dyn.update(us)
        if d >= ecut_cls:
            erecent_cls.update(us)
    def _eis_recent(p):
        lk = p['url'].rstrip('/').lower()
        return lk in (erecent_cls if p['source'] == '经典精选' else erecent_dyn)
    egroups = {}
    for p in epool:
        if not _eis_recent(p):
            egroups.setdefault(p['source'], []).append(p)
    for g in egroups.values():
        rng.shuffle(g)
    elast = {}
    for d, urls in ehist.items():
        for u in urls:
            lk = u.rstrip('/').lower()
            if lk not in elast or d > elast[lk]:
                elast[lk] = d
    etoday, epicked, eused = [], set(), set()
    while len(etoday) < LIT_ESSAY_DAILY_N:
        progressed = False
        for src in _LIT_ESSAY_SRC_ORDER:
            if len(etoday) >= LIT_ESSAY_DAILY_N:
                break
            g = egroups.get(src) or []
            while g:
                p = g.pop(0)
                if p['url'] in epicked:
                    continue
                a = (p.get('author') or '').strip()
                if a and a in eused:   # 同一作者一天只出一篇
                    continue
                etoday.append(p); epicked.add(p['url']); progressed = True
                if a:
                    eused.add(a)
                break
        if not progressed:
            break
    if len(etoday) < LIT_ESSAY_DAILY_N:
        erest = [p for p in epool if p['url'] not in epicked]
        erest.sort(key=lambda p: elast.get(p['url'].rstrip('/').lower(), ''))
        etoday.extend(erest[:LIT_ESSAY_DAILY_N - len(etoday)])
    etoday = etoday[:LIT_ESSAY_DAILY_N]
    ehist[today.isoformat()] = [p['url'] for p in etoday]
    ecut = (today - datetime.timedelta(days=LIT_ESSAY_HISTORY_DAYS)).isoformat()
    ehist = {d: v for d, v in ehist.items() if d >= ecut}
    estats = dict(Counter(p['source'] for p in epool))
    print('[literature] 散文池 %d 篇（%s），今日新入 %d 篇，本轮新抓 %d 篇；今日选 %d 篇：%s' % (
        len(epool), '，'.join('%s %d' % (k, v) for k, v in estats.items()), eadd, len(essay_fresh),
        len(etoday), '，'.join('%s' % p['title'] for p in etoday[:4])), flush=True)

    return {'poems': pool, 'essays': epool,
            'today': {'date': today.isoformat(), 'poems': today_pick, 'essays': etoday},
            'shown': hist, 'shownEssays': ehist, 'poolStats': stats, 'essayPoolStats': estats,
            'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

# ---------------- 历史热帖 · 国家人文历史（www.gjrwls.com，每日 5 条，池子滚动轮换） ----------------
# 2026-12-29：原「全历史热帖」= 5 条写死的 allhistory 静态条目，从不抓取；
# 实测全历史(m2.allhistory.com / m.allhistory.com) 列表接口 /api/m/homepage/... 全部 401（需登录/签名），
# 服务端 SSR 列表路由 500/600 已失效，搜索与全站入口亦拿不到文章 id，无法作为每日抓取源；
# 仅文章详情页可 SSR 访问，不适合做轮换池。故改用可公开抓取的《国家人文历史》官网（gjrwls.com）：
# 抓 4 个频道列表页（每频道首页 + 1 个随机分页）入池，摘要回源取文章页 og:description，池上限 300，每日轮换 5 条。
HIST_SRC = '国家人文历史'
HIST_SITE = 'https://www.gjrwls.com'
HIST_CHANNELS = [('jinghua', '精华'), ('people', '人物'), ('military', '军事史'), ('geography', '人文地理')]
HIST_DAILY_N = 5
HIST_POOL_CAP = 300
HIST_AVOID_DAYS = 14
HIST_HISTORY_DAYS = 60
HIST_SUMMARY_FETCH_CAP = 16
_HIST_CH_RE = re.compile(r'href=["\'](?:https?://www\.gjrwls\.com)?/(jinghua|people|military|geography)/(20\d{2})(\d{2})(\d{2})/(\d+)\.html["\'][^>]*>([\s\S]{2,90}?)</a>')

def _hist_parse_html(h):
    out, seen = [], set()
    for m in _HIST_CH_RE.finditer(h):
        ch, y, mo, dy, aid, raw = m.groups()
        title = clean_text(raw)
        title = re.sub(r'\s+', ' ', title).strip()
        if not (6 <= len(title) <= 60) or not re.search(r'[\u4e00-\u9fff]', title):
            continue
        url = '%s/%s/%s%s%s/%s.html' % (HIST_SITE, ch, y, mo, dy, aid)
        if url in seen:
            continue
        seen.add(url)
        label = dict(HIST_CHANNELS).get(ch, '历史')
        out.append({'title': title, 'summary': '', 'tag': label, 'url': url, 'source': HIST_SRC,
                    'date': '%s-%s-%s' % (y, mo, dy)})
    return out

def _hist_fetch(rng):
    out = []
    def _one(url):
        try:
            return fetch(url, 20)
        except Exception as e:
            print('[warn] 历史源 %s 失败: %s' % (url, e), flush=True)
            return ''
    tasks = []
    for ch, _ in HIST_CHANNELS:
        tasks.append('%s/%s/index.html' % (HIST_SITE, ch))
    with ThreadPoolExecutor(max_workers=4) as ex:
        pages = list(ex.map(_one, tasks))
    for (ch, _), h in zip(HIST_CHANNELS, pages):
        if not h:
            continue
        out.extend(_hist_parse_html(h))
        mx = [int(x) for x in re.findall(r'index_(\d+)\.html', h)]
        if mx and max(mx) >= 2:
            pg = rng.randint(2, max(mx))
            h2 = _one('%s/%s/index_%d.html' % (HIST_SITE, ch, pg))
            if h2:
                out.extend(_hist_parse_html(h2))
    return out

_HIST_DESC_RE = re.compile(r'<meta[^>]+(?:name|property)=["\'](?:og:description|description|og:title)["\'][^>]+content=["\']([^"\']{5,300})["\']', re.I)

def _hist_fill_summary(it):
    h = ''
    for attempt in range(2):
        try:
            h = fetch(it['url'], 15)
            break
        except Exception:
            time.sleep(0.8 * (attempt + 1))
    if not h:
        return
    for m in _HIST_DESC_RE.finditer(h):
        t = clean_text(m.group(1))
        if len(t) >= 8 and t != it.get('title'):
            it['summary'] = t[:80]
            return

def gen_allhistory(out_dir='data'):
    today = datetime.date.today()
    today_s = today.isoformat()
    rng = random.Random('mednotes-hist-' + today_s)
    try:
        with open(os.path.join(out_dir, 'history.json'), encoding='utf-8') as f:
            prev = json.load(f) or {}
    except Exception:
        prev = {}
    pool, idx, shown = [], {}, {}
    def _push(it, fs=None):
        url = (it.get('url') or '').strip()
        title = (it.get('title') or '').strip()
        if not url or not title or 'allhistory.com' in url or 'gjrwls.com' not in url or url in idx:
            return False
        rec = {'title': title, 'summary': (it.get('summary') or '').strip(),
               'tag': it.get('tag') or '历史', 'url': url, 'source': HIST_SRC,
               'date': it.get('date') or '', 'firstSeen': fs or it.get('firstSeen') or today_s}
        idx[url] = len(pool)
        pool.append(rec)
        return True
    for it in (prev.get('pool') or prev.get('items') or []):
        _push(it, it.get('firstSeen'))
    for d, urls in (prev.get('shown') or {}).items():
        try:
            dd = datetime.date.fromisoformat(d)
        except Exception:
            continue
        if (today - dd).days <= HIST_HISTORY_DAYS and isinstance(urls, list):
            shown[d] = list(urls)
    fresh = []
    try:
        fresh = _hist_fetch(rng)
    except Exception as e:
        print('[warn] 历史源抓取失败: %s' % e, flush=True)
    new_items = [it for it in fresh if _push(it)]
    # 池内缺摘要的条目回源补 og:description（优先新入池的，每次最多 16 条，未补完的次日继续）
    todo = sorted([p for p in pool if not p.get('summary')], key=lambda p: (p.get('firstSeen') or '', p.get('date') or ''), reverse=True)[:HIST_SUMMARY_FETCH_CAP]
    if todo:
        with ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(_hist_fill_summary, todo))
    print('[history] 源=%s 抓取 %d 条，新入池 %d 条，池内 %d 条，摘要补全 %d/%d' % (
        HIST_SRC, len(fresh), len(new_items), len(pool), sum(1 for p in todo if p.get('summary')), len(todo)), flush=True)
    if not pool:
        return {'items': []}
    if len(pool) > HIST_POOL_CAP:
        pool.sort(key=lambda p: (p.get('firstSeen') or '', p.get('date') or ''), reverse=True)
        pool = pool[:HIST_POOL_CAP]
        idx = {p['url']: i for i, p in enumerate(pool)}
    pick = []
    if today_s in shown:
        pick = [pool[idx[u]] for u in shown[today_s] if u in idx]
    if len(pick) < HIST_DAILY_N:
        recent = set()
        for d, urls in shown.items():
            try:
                dd = datetime.date.fromisoformat(d)
            except Exception:
                continue
            if 0 <= (today - dd).days <= HIST_AVOID_DAYS:
                recent.update(urls)
        last_show = {}
        for d, urls in shown.items():
            for u in urls:
                if u not in last_show or d > last_show[u]:
                    last_show[u] = d
        have = {p['url'] for p in pick}
        cands = [p for p in pool if p['url'] not in have and p['url'] not in recent]
        def _score(p):
            ls = last_show.get(p['url'])
            if ls is None:
                return (0, -int((p.get('date') or '0').replace('-', '') or 0))
            return (1, int(ls.replace('-', '')))
        cands.sort(key=_score)
        for p in cands:
            pick.append(p)
            if len(pick) >= HIST_DAILY_N:
                break
    if len(pick) < HIST_DAILY_N:
        have = {p['url'] for p in pick}
        for p in pool:
            if p['url'] not in have:
                pick.append(p)
                if len(pick) >= HIST_DAILY_N:
                    break
    pick = pick[:HIST_DAILY_N]
    shown = {k: v for k, v in shown.items() if 0 <= (today - datetime.date.fromisoformat(k)).days <= HIST_HISTORY_DAYS}
    shown[today_s] = [p['url'] for p in pick]
    print('[history] 今日 %d 条：%s' % (len(pick), '；'.join(p['title'] for p in pick)), flush=True)
    return {'items': pick, 'pool': pool, 'shown': shown,
            'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

# ===== 百科精选 · 科普中国（www.kepuchina.cn）每日 10 条 =====
# 2026-12-29：原来源「中国大百科全书 www.zgbk.com」整站被网宿云安全 WAF 拦截（首页/详情页/接口全 403，
# 换 UA/Referer/HTTP 协议/无 www 域名均无效，针对云主机 IP 封禁，GitHub Actions 上同样失败），
# 改为抓取「科普中国」官网首页文章列表（30+ 条/日，持续更新），沿用「池子 + shown 历史」每日轮换去重。
BAIKE_HOME = 'https://www.kepuchina.cn/'
BAIKE_SRC = '科普中国'
BAIKE_DAILY_N = 10
BAIKE_POOL_CAP = 300
BAIKE_AVOID_DAYS = 14
BAIKE_HISTORY_DAYS = 60
_BAIKE_LINK_RE = re.compile(
    r'<a[^>]+href=["\']([^"\']*articleinfo[^"\']*ar_id=(\d+)[^"\']*)["\'][^>]*>([\s\S]{2,160}?)</a>', re.I)
_BAIKE_TAG = {'0': '科普', '2': '前沿科技'}

def _baike_clean_title(t):
    t = clean_text(t)
    # 去掉「科普一下丨」「节气中的水智慧 | 」这类栏目前缀
    return re.sub(r'^[^丨|｜]{1,12}[丨|｜]\s*', '', t).strip()

def _baike_fetch():
    h = fetch(BAIKE_HOME, TIMEOUT)
    out, seen = [], set()
    for m in _BAIKE_LINK_RE.finditer(h):
        href, raw_title = m.group(1), m.group(3)
        title = _baike_clean_title(raw_title)
        if len(title) < 6 or len(title) > 60:
            continue
        if re.search(r'第[一二三四五六七八九十0-9]+集|（[上中下]）$', title):
            continue
        if not re.search(r'[\u4e00-\u9fff]', title):
            continue
        url = urllib.parse.urljoin(BAIKE_HOME, html.unescape(href))
        if url in seen:
            continue
        seen.add(url)
        cls = re.search(r'classify=(\d+)', href)
        tag = _BAIKE_TAG.get(cls.group(1) if cls else '', '科普')
        out.append({'title': title, 'en': '', 'tag': tag,
                    'summary': BAIKE_SRC + ' · ' + tag, 'url': url, 'source': BAIKE_SRC})
    return out

def gen_baike(out_dir='data'):
    today = datetime.date.today()
    today_s = today.isoformat()
    try:
        with open(os.path.join(out_dir, 'baike.json'), encoding='utf-8') as f:
            prev = json.load(f) or {}
    except Exception:
        prev = {}
    pool, idx, shown = [], {}, {}
    def _push(it, first_seen=None):
        url = (it.get('url') or '').strip()
        if not url or 'zgbk.com' in url or url in idx:
            return
        it = dict(it)
        it.setdefault('source', BAIKE_SRC)
        it.setdefault('firstSeen', first_seen or today_s)
        idx[url] = len(pool)
        pool.append(it)
    for it in (prev.get('pool') or prev.get('items') or []):
        _push(it, it.get('firstSeen'))
    for d, urls in (prev.get('shown') or {}).items():
        try:
            dd = datetime.date.fromisoformat(d)
        except Exception:
            continue
        if (today - dd).days <= BAIKE_HISTORY_DAYS and isinstance(urls, list):
            shown[d] = list(urls)
    fresh = []
    try:
        fresh = _baike_fetch()
    except Exception as e:
        print('[warn] baike 抓取失败: %s' % e, flush=True)
    before = len(pool)
    for it in fresh:
        _push(it, today_s)
    print('[baike] 源=%s 抓取 %d 条，新入池 %d 条，池内 %d 条' % (BAIKE_SRC, len(fresh), len(pool) - before, len(pool)), flush=True)
    if not pool:
        return {'items': []}
    if len(pool) > BAIKE_POOL_CAP:  # 池封顶：优先保留新入池条目
        keep = sorted(range(len(pool)), key=lambda i: (pool[i].get('firstSeen') or '', i), reverse=True)[:BAIKE_POOL_CAP]
        keep_set = set(keep)
        pool = [p for i, p in enumerate(pool) if i in keep_set]
        idx = {p['url']: i for i, p in enumerate(pool)}
    pick = []
    if today_s in shown:  # 当日已选过则保持稳定
        pick = [pool[idx[u]] for u in shown[today_s] if u in idx]
    if len(pick) < BAIKE_DAILY_N:
        recent = set()
        for d, urls in shown.items():
            try:
                dd = datetime.date.fromisoformat(d)
            except Exception:
                continue
            if 0 <= (today - dd).days <= BAIKE_AVOID_DAYS:
                recent.update(urls)
        last_show = {}
        for d, urls in shown.items():
            for u in urls:
                if u not in last_show or d > last_show[u]:
                    last_show[u] = d
        have = {p['url'] for p in pick}
        cands = [p for p in pool if p['url'] not in have and p['url'] not in recent]
        def _score(p):
            ls = last_show.get(p['url'])
            fs = ''.join(ch for ch in (p.get('firstSeen') or '') if ch.isdigit())
            if ls is None:
                return (0, -int(fs or 0))   # 未展示过：新入池优先
            return (1, int(''.join(ch for ch in ls if ch.isdigit()) or 0))
        cands.sort(key=_score)
        for p in cands:
            pick.append(p)
            if len(pick) >= BAIKE_DAILY_N:
                break
    if len(pick) < BAIKE_DAILY_N:  # 池不足时补齐（忽略回避）
        have = {p['url'] for p in pick}
        for p in pool:
            if p['url'] not in have:
                pick.append(p)
                if len(pick) >= BAIKE_DAILY_N:
                    break
    pick = pick[:BAIKE_DAILY_N]
    shown = {k: v for k, v in shown.items() if 0 <= (today - datetime.date.fromisoformat(k)).days <= BAIKE_HISTORY_DAYS}
    shown[today_s] = [p['url'] for p in pick]
    print('[baike] 今日 %d 条：%s' % (len(pick), '；'.join(p['title'] for p in pick[:3])), flush=True)
    return {'items': pick, 'pool': pool, 'shown': shown,
            'lastUpdated': datetime.datetime.now(datetime.timezone.utc).isoformat()}

def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else 'data'
    import os
    os.makedirs(out_dir, exist_ok=True)
    results = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        jobs = {'papers': ex.submit(gen_papers), 'mednews': ex.submit(gen_mednews, out_dir), 'briefing': ex.submit(gen_briefing), 'douban': ex.submit(gen_douban), 'literature': ex.submit(gen_literature, out_dir), 'history': ex.submit(gen_allhistory, out_dir), 'baike': ex.submit(gen_baike, out_dir)}
        for name, fut in jobs.items():
            try:
                results[name] = fut.result()
            except Exception as e:
                print('[warn] %s 生成失败: %s' % (name, e), flush=True)
                results[name] = {'items': []} if name != 'briefing' else {'categories': []}
    for name in ('papers', 'mednews', 'briefing', 'douban', 'literature', 'history', 'baike'):
        path = os.path.join(out_dir, name + '.json')
        if name == 'baike' and not results[name].get('items') and os.path.exists(path):
            print('SKIP baike -> 抓取失败，保留上次数据', flush=True)
            continue
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(results[name], f, ensure_ascii=False, indent=1)
        if name == 'literature':
            n = len(results[name].get('poems', []))
        elif name == 'briefing':
            n = sum(len(c.get('items', [])) for c in results[name].get('categories', []))
        else:
            n = len(results[name].get('items', []))
        print('OK %s -> %s (%d items)' % (name, path, n), flush=True)

if __name__ == '__main__':
    main()
