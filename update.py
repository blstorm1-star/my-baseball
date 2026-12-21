"""사회인야구 개인 홈페이지 데이터 업데이트 스크립트.

안양리그(alb.or.kr), 시흥시야구소프트볼협회(shbaseball.co.kr), 유니크플레이(unique-play.com)에서
내 팀들의 경기기록·선수기록을 모아 data.js / data.json 으로 저장한다.

사용법:  py update.py          (또는 '업데이트.bat' 더블클릭)
설정:    config.json 의 seasons(가져올 연도), teams(팀 목록)
외부 라이브러리 없이 파이썬 기본 기능만 사용한다.
"""
import hashlib
import json
import os
import re
import socket
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

BASE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) personal-baseball-page"
ALB = "http://www.alb.or.kr"  # 이 사이트의 https 는 오래된 암호화라 파이썬이 거부함
SH = "https://www.shbaseball.co.kr"

errors = []


def log(msg):
    print(msg, flush=True)


# 안양리그(alb.or.kr)는 DNS 서버가 하나뿐이라 가끔 주소를 못 찾는다(구글 DNS 등에서 실패).
# 그럴 땐 다른 공개 DNS(DoH)로 IP를 찾고, 그것도 안 되면 마지막으로 확인된 IP로 접속한다.
KNOWN_IP = {"www.alb.or.kr": "115.68.112.27"}
DOH = ["https://cloudflare-dns.com/dns-query?name={}&type=A",
       "https://dns.google/resolve?name={}&type=A"]
_ip_cache = {}


def resolve_ip(host):
    if host in _ip_cache:
        return _ip_cache[host]
    for tmpl in DOH:
        try:
            req = urllib.request.Request(tmpl.format(host),
                                         headers={"Accept": "application/dns-json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                ans = json.loads(r.read().decode()).get("Answer") or []
            ips = [a["data"] for a in ans if a.get("type") == 1]
            if ips:
                _ip_cache[host] = ips[0]
                return ips[0]
        except Exception:  # noqa: BLE001
            pass
    ip = KNOWN_IP.get(host)
    if ip:
        _ip_cache[host] = ip
    return ip


def _dns_failed(e):
    r = getattr(e, "reason", None)
    return isinstance(r, socket.gaierror) or "name resolution" in str(e) or "getaddrinfo" in str(e)


def fetch(url, encoding="utf-8", tries=3, data=None):
    """data(dict)를 주면 POST 로 보낸다."""
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode(encoding, errors="replace")
        except Exception as e:  # noqa: BLE001
            u = urllib.parse.urlsplit(url)
            if _dns_failed(e) and u.scheme == "http":
                ip = resolve_ip(u.hostname)
                if ip:
                    log(f"  DNS 실패 → {u.hostname} 를 {ip} 로 직접 접속")
                    alt = urllib.request.Request(u._replace(netloc=ip).geturl(), data=body,
                                                 headers={"User-Agent": UA, "Host": u.netloc})
                    try:
                        with urllib.request.urlopen(alt, timeout=30) as r:
                            return r.read().decode(encoding, errors="replace")
                    except Exception:  # noqa: BLE001
                        pass
            if i == tries - 1:
                raise
            time.sleep(1.5)
    return ""


# ---------------------------------------------------------------- HTML 표 파서
class TableParser(HTMLParser):
    """페이지의 모든 <table>을 [행][셀] 텍스트 목록으로 바꾼다 (중첩 표 지원)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.stack.append({"rows": [], "row": None, "cell": None})
        elif not self.stack:
            return
        elif tag == "tr":
            self.stack[-1]["row"] = []
        elif tag in ("td", "th") and self.stack[-1]["row"] is not None:
            self.stack[-1]["cell"] = []
        elif tag == "br" and self.stack[-1]["cell"] is not None:
            self.stack[-1]["cell"].append(" ")

    def handle_endtag(self, tag):
        if not self.stack:
            return
        t = self.stack[-1]
        if tag in ("td", "th") and t["cell"] is not None and t["row"] is not None:
            t["row"].append(re.sub(r"\s+", " ", "".join(t["cell"])).strip())
            t["cell"] = None
        elif tag == "tr" and t["row"] is not None:
            t["rows"].append(t["row"])
            t["row"] = None
        elif tag == "table":
            self.tables.append(self.stack.pop()["rows"])

    def handle_data(self, data):
        if self.stack and self.stack[-1]["cell"] is not None:
            self.stack[-1]["cell"].append(data)


def tables_of(html):
    p = TableParser()
    p.feed(html)
    return p.tables


def find_table(tables, *must):
    """첫 행(헤더)에 must 문자열이 모두 들어있는 표를 찾는다."""
    for t in tables:
        for hi, row in enumerate(t[:3]):
            joined = "|".join(row)
            if all(m in joined for m in must):
                return row, [r for r in t[hi + 1:] if any(c for c in r)]
    return None, []


def num(v):
    v = (v or "").strip()
    if v in ("", "-"):
        return None
    try:
        return int(v) if re.fullmatch(r"-?\d+", v) else float(v)
    except ValueError:
        return v


def ip_text(v):
    """이닝 표기 통일: '4 ⅔' / '4.2' -> '4 2/3'."""
    v = (v or "").strip()
    if not v:
        return ""
    v = v.replace("⅓", " 1/3").replace("⅔", " 2/3")
    m = re.fullmatch(r"(\d+)\.([012])", v)
    if m:
        v = m.group(1) + (f" {m.group(2)}/3" if m.group(2) != "0" else "")
    return re.sub(r"\s+", " ", v).strip()


def ip_outs(v):
    v = ip_text(v)
    m = re.fullmatch(r"(\d+)(?: ([12])/3)?", v)
    if not m:
        return 0
    return int(m.group(1)) * 3 + int(m.group(2) or 0)


def add_rates(b):
    """OBP/SLG/OPS 가 없으면 계산한다."""
    ab, h = b.get("AB") or 0, b.get("H") or 0
    bb, hbp = b.get("BB") or 0, b.get("HBP") or 0
    d2, d3, hr = b.get("2B") or 0, b.get("3B") or 0, b.get("HR") or 0
    sf = b.get("SF") or 0
    if b.get("AVG") is None:
        b["AVG"] = round(h / ab, 3) if ab else 0.0
    if b.get("OBP") is None:
        den = ab + bb + hbp + sf
        b["OBP"] = round((h + bb + hbp) / den, 3) if den else 0.0
    if b.get("SLG") is None:
        tb = h + d2 + 2 * d3 + 3 * hr
        b["SLG"] = round(tb / ab, 3) if ab else 0.0
    if b.get("OPS") is None:
        b["OPS"] = round((b["OBP"] or 0) + (b["SLG"] or 0), 3)
    return b


# ================================================================ 안양리그 (ALB)
def alb_q(s):
    return urllib.parse.quote(s, encoding="cp949")


ALB_BAT_HEAD = ["R.", "PLAYERS", "TEAMS", "TG", "PG", "AVG", "OBP", "SLG", "OPS", "TPA", "AB",
                "HIT", "2B", "3B", "HR", "BB", "HBP", "SFH", "SO", "RBI", "RUN", "SB", "CS",
                "ERR", "QYTD"]
ALB_PIT_HEAD = ["R.", "PLAYERS", "TEAMS", "TG", "PG", "IP", "TBF", "NP", "WIN", "LOSS", "SAVE",
                "HOLD", "HIT", "HR", "BB", "HBP", "SO", "R", "ER", "ERA", "AVG", "OBP", "QYTD"]
ALB_BAT = {"TG": None, "PG": "G", "AVG": "AVG", "OBP": "OBP", "SLG": "SLG", "OPS": "OPS",
           "TPA": "PA", "AB": "AB", "HIT": "H", "2B": "2B", "3B": "3B", "HR": "HR",
           "BB": "BB", "HBP": "HBP", "SFH": "SAC", "SO": "SO", "RBI": "RBI", "RUN": "R",
           "SB": "SB", "CS": "CS", "ERR": "E"}
ALB_PIT = {"PG": "G", "IP": "IP", "TBF": "TBF", "NP": "NP", "WIN": "W", "LOSS": "L",
           "SAVE": "SV", "HOLD": "HLD", "HIT": "H", "HR": "HR", "BB": "BB", "HBP": "HBP",
           "SO": "SO", "R": "R", "ER": "ER", "ERA": "ERA"}


def alb_roster(team):
    url = (f"{ALB}/s/teams/index.php?id=teams_players&sc={team['sc']}"
           f"&team={alb_q(team['name'])}&order=xb&gyear={datetime.now().year}")
    head, rows = find_table(tables_of(fetch(url, "cp949")), "선수명", "배번", "포지션")
    roster = {}
    if head:
        ix = {}
        for i, h in enumerate(head):
            ix.setdefault(h, i)  # '선수명' 열이 두 번 나온다: 앞의 것 사용
        for r in rows:
            if len(r) <= ix["배번"]:
                continue
            name = re.sub(r"\s*\(.*?\)", "", r[ix["선수명"]]).strip()
            roster[name] = {"no": r[ix["배번"]], "pos": r[ix["포지션"]].replace("수수", "수"),
                            "role": r[ix.get("직책", 1)]}
    return roster, url


ALB_COMP = {"협": "연합회장기", "시": "시장기", "플": "플레이오프", "국": "국회의원기", "생": "생체기"}
ALB_PLACE = {"석": "석수구장", "박": "박달구장"}


def alb_schedule(team, seasons):
    """팀 페이지의 '경기 일정' 상자에서 아직 치르지 않은 경기(다음 해로 이월된 경기 포함)를 읽는다."""
    today = datetime.now().strftime("%Y-%m-%d")
    out, seen = [], set()
    for year in sorted(set(seasons) | {datetime.now().year}):
        url = (f"{ALB}/s/teams/index.php?id=teams_players&sc={team['sc']}"
               f"&team={alb_q(team['name'])}&order=xb&gyear={year}")
        page = fetch(url, "cp949")
        box = page[page.find("schedule-list-wrapper"):]
        box = box[:box.find("</table>")]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", box, re.S):
            tds = [re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", x))).strip()
                   for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(tds) < 3:
                continue
            m = re.search(r"(?:^(\S+)\s+)?(\d{4})/(\d{1,2})/(\d{1,2})/?\s*(?:\([^)]*\))?\s*(\d{1,2}:\d{2})?", tds[0])
            if not m:
                continue
            date = f"{m.group(2)}-{int(m.group(3)):02d}-{int(m.group(4)):02d}"
            opp = re.sub(r"\(\d+\)$", "", re.sub(r"^vs\.?\s*", "", tds[1])).strip()
            if date < today or not opp or (date, opp) in seen:
                continue
            seen.add((date, opp))
            abbr = m.group(1) or ""
            out.append({"season": year, "date": date, "time": (m.group(5) or "").zfill(5) if m.group(5) else "",
                        "comp": ALB_COMP.get(abbr, abbr), "opp": opp, "home": None, "rf": None, "ra": None,
                        "result": "예정", "note": "", "place": ALB_PLACE.get(tds[2], tds[2]), "link": ""})
    return out


def alb_stats(team, season, comp, kind):
    page = "stand_bat" if kind == "bat" else "stand_pit"
    order = "order=avg&sort=desc" if kind == "bat" else "order=era&sort=asc"
    url = (f"{ALB}/s/{page}/index.php?id=stats&league={alb_q(comp)}&sc={team['sc']}"
           f"&gyear={season}&{order}&mode=total&team={alb_q(team['name'])}")
    html = fetch(url, "cp949")
    out = []
    # 정렬 중인 열은 헤더 모양이 달라 자동 인식이 불안정하므로 고정 열 순서를 쓴다.
    head = ALB_BAT_HEAD if kind == "bat" else ALB_PIT_HEAD
    # 이 페이지는 표 태그가 깨져 있어 선수 행(class=list2)을 직접 읽는다.
    rows = []
    for tr in re.findall(r"<tr[^>]*class=list2[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        rows.append([re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", c))).strip()
                     for c in cells])
    mp = ALB_BAT if kind == "bat" else ALB_PIT
    for r in rows:
        if len(r) != len(head):
            if len(r) > 3 and team["name"] in r:
                errors.append(f"{team['name']} {season} {comp} {kind}: 열 개수 {len(r)} (예상 {len(head)}) - 사이트 형식 변경 확인 필요")
            continue
        d = dict(zip(head, r))
        if d.get("TEAMS", "").strip() != team["name"]:
            continue
        p = {"name": d["PLAYERS"].strip()}
        for src, dst in mp.items():
            if dst and src in d:
                p[dst] = ip_text(d[src]) if dst == "IP" else num(d[src])
        out.append(add_rates(p) if kind == "bat" else p)
    return out, url


def alb_game_info(link):
    """ALB 경기 페이지에서 구장과 시작 시각을 읽는다. 예: '2026년 ◆ 연합회장기 ◆ 일요 ◆ 통합 ◆ 석수 ◆ 승인…'"""
    try:
        text = re.sub(r"<[^>]+>", " ", fetch(link, "cp949")).replace("&nbsp;", " ")
    except Exception:  # noqa: BLE001
        return "", ""
    place = ""
    m = re.search(r"\d{4}년[ \t]*◆([^\n]*)", text)
    if m:
        # [대회, 요일리그, 구분, 구장, 승인 여부]
        parts = [p.strip() for p in m.group(1).split("◆")]
        if len(parts) >= 4 and 0 < len(parts[3]) <= 12:
            place = parts[3] if parts[3].endswith("구장") else parts[3] + "구장"
    t = re.search(r"\d{4}년\s*\d{1,2}월\s*\d{1,2}일\s*\([^)]*\)\s*(\d{1,2}:\d{2})", text)
    return place, (t.group(1).zfill(5) if t else "")


def alb_team(team, seasons):
    log(f"[안양리그] {team['name']}")
    res = {"games": [], "stats": [], "roster": {}}
    try:
        res["roster"], res["rosterUrl"] = alb_roster(team)
    except Exception as e:  # noqa: BLE001
        errors.append(f"{team['name']} 선수명단: {e}")

    url = (f"{ALB}/s/team_stats/index.php?id=stats&sc={team['sc']}"
           f"&gyear={max(seasons)}&team={alb_q(team['name'])}")
    res["teamUrl"] = url
    res["teamLinks"] = [{"label": team.get("league", "안양리그").split(" · ")[0], "url": url}]
    page = fetch(url, "cp949")
    # 경기일 칸의 링크 = 그 경기의 박스스코어 페이지 (경기일+상대팀으로 찾는다)
    game_no = {}
    for m in re.finditer(r"no=(\d+)[^>]*>.{0,80}?(\d{4}/\d{1,2}/\d{1,2}).{0,400}?oppteam=([^ >&]+)", page, re.S):
        game_no.setdefault((m.group(2), m.group(3)), m.group(1))
    head, rows = find_table(tables_of(page), "대회명", "경기일", "상대팀", "승부")
    if head:
        ix = {h: i for i, h in enumerate(head)}
        for r in rows:
            if len(r) < len(head):
                continue
            g = lambda k: r[ix[k]] if k in ix else ""  # noqa: E731
            season = num(g("소속연도"))
            if season not in seasons:
                continue
            y, m, dd = (g("경기일").split("/") + ["", "", ""])[:3]
            date = f"{y}-{int(m):02d}-{int(dd):02d}" if m and dd else g("경기일")
            rf, ra = num(g("득점")), num(g("실점"))
            no = game_no.get((g("경기일"), g("상대팀")))
            link = f"{ALB}/z/view.php?id=game&category={team['sc']}&no={no}" if no else ""
            place, gtime = alb_game_info(link) if link else ("", "")
            res["games"].append({
                "season": season, "date": date, "time": gtime, "comp": g("대회명"),
                "opp": g("상대팀"), "home": None, "rf": rf, "ra": ra,
                "result": g("승부"), "note": "", "place": place,
                "bat": {"PA": num(g("타석")), "AB": num(g("타수")), "H": num(g("안타")),
                        "HR": num(g("홈런")), "AVG": num(g("타율")), "E": num(g("실책"))},
                "pit": {"IP": ip_text(g("이닝")), "ER": num(g("자책점")), "ERA": num(g("방어율"))},
                "link": link,
            })
    log(f"  경기 {len(res['games'])}건")
    try:
        sched = alb_schedule(team, seasons)
        res["games"] += sched
        log(f"  예정 경기 {len(sched)}건")
    except Exception as e:  # noqa: BLE001
        errors.append(f"{team['name']} 경기일정: {e}")

    for season in seasons:
        for comp in team.get("competitions", ["연합회장기"]):
            entry = {"season": season, "comp": comp, "batters": [], "pitchers": []}
            for kind in ("bat", "pit"):
                try:
                    players, src = alb_stats(team, season, comp, kind)
                    entry["batters" if kind == "bat" else "pitchers"] = players
                    entry["src_" + kind] = src
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{team['name']} {season} {comp} {kind}: {e}")
            if entry["batters"] or entry["pitchers"]:
                for p in entry["batters"] + entry["pitchers"]:
                    info = res["roster"].get(p["name"])
                    if info:
                        p["no"] = info["no"]
                res["stats"].append(entry)
                log(f"  {season} {comp}: 타자 {len(entry['batters'])} / 투수 {len(entry['pitchers'])}")

    res["standings"] = []
    for season in seasons:
        for comp in team.get("competitions", ["연합회장기"]):
            if comp == "플레이오프":
                continue  # 토너먼트라 순위표가 없음
            try:
                st = alb_standings(team, season, comp)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{team['name']} {season} {comp} 순위: {e}")
                continue
            if st:
                res["standings"].append(st)
                log(f"  {season} {comp} 순위: {st['myRank']} / {len(st['rows'])}팀")
    return res


def alb_standings(team, season, comp):
    """안양리그 팀순위: 대회의 모든 리그(비산·호계·평촌…) 순위표. 우리 팀 리그가 기본."""
    url = (f"{ALB}/s/stand_team/stand_team_main_new.php?sc={team['sc']}"
           f"&league={alb_q(comp)}&gyear={season}")
    groups, mine, my_group = [], None, ""
    for t in tables_of(fetch(url, "cp949")):
        rows = [r for r in t if any(c for c in r)]
        heads = [r for r in rows if len(r) >= 6 and r[0] == "R."]
        if len(heads) != 1:
            continue  # 리그 하나짜리 표만 (바깥 틀 표 제외)
        name, section, out = heads[0][1], "", []
        for r in rows:
            if len(r) == 1:
                section = r[0]
            elif len(r) >= 6 and r[0] != "R." and r[1]:
                w, d, l = num(r[3]) or 0, num(r[4]) or 0, num(r[5]) or 0
                row = {"section": section, "rank": num(r[0]), "team": r[1], "G": num(r[2]),
                       "W": w, "L": l, "D": d, "PCT": round(w / (w + l), 3) if w + l else 0.0,
                       "mine": r[1] == team["name"]}
                if row["mine"]:
                    mine, my_group = row, name
                out.append(row)
        if out and name not in [g["name"] for g in groups]:
            groups.append({"name": name, "rows": out})
    if not mine or not (mine["G"] or 0):
        return None  # 그 시즌 그 대회에 참가하지 않음
    rank = f"{mine['rank']}위" + (f" ({mine['section']})" if mine["section"] else "")
    rows = next(g["rows"] for g in groups if g["name"] == my_group)
    return {"season": season, "comp": comp, "group": my_group, "groups": groups, "rows": rows,
            "myRank": rank, "src": url, "cols": ["G", "W", "D", "L", "PCT"]}


# ================================================================ 시흥시 (SH)
SH_BAT_EN = {"AVG": "AVG", "G": "G", "PA": "PA", "AB": "AB", "H": "H", "2B": "2B", "3B": "3B",
             "HR": "HR", "RBI": "RBI", "R": "R", "SB": "SB", "BB": "BB", "HBP": "HBP",
             "SO": "SO", "C.S": "CS", "S.G": "SAC", "S.F": "SF", "D.P": "GDP",
             "SLG": "SLG", "OBP": "OBP"}
SH_PIT_KO = {"평균자책점": "ERA", "경기": "G", "승리": "W", "패배": "L", "세이브": "SV", "홀드": "HLD",
             "이닝": "IP", "피안타": "H", "피홈런": "HR", "볼넷": "BB", "사구": "HBP", "삼진": "SO",
             "실점": "R", "자책점": "ER", "상대타자수": "TBF", "투구수": "NP"}


def split_name(s):
    m = re.match(r"(.*?)\s*\((\w*)\)\s*$", s)
    return (m.group(1).strip(), m.group(2)) if m else (s.strip(), "")


def sh_players(html, kind):
    tabs = [t for t in tables_of(html) if len(t) >= 1]
    if kind == "bat":
        names_h, names = find_table(tabs, "선수명")
        # 상세표: 영문 약어가 들어있는 헤더 + 'SLG'
        head, rows = find_table(tabs, "SLG", "OBP")
    else:
        names_h, names = find_table(tabs, "선수명")
        head, rows = find_table(tabs, "평균자책점", "홀드")
        if not head:
            head, rows = find_table(tabs, "평균자책점", "이닝")
    if not head or not names_h:
        return []
    ni = names_h.index("선수명")
    keys = []
    for h in head:
        if kind == "bat":
            m = re.search(r"\b([A-Z0-9][A-Z0-9./]*) \(", h)
            keys.append(SH_BAT_EN.get(m.group(1)) if m else None)
        else:
            keys.append(SH_PIT_KO.get(h.strip()))
    out = []
    for nr, r in zip(names, rows):
        if len(nr) <= ni or len(r) < len(head) or not nr[ni]:
            continue
        name, no = split_name(nr[ni])
        p = {"name": name, "no": no}
        for k, v in zip(keys, r):
            if not k or k in p:
                continue
            if k == "HR":
                v = v.split("(")[0]
            p[k] = ip_text(v) if k == "IP" else num(v)
        out.append(add_rates(p) if kind == "bat" else p)
    return out


GAME_ROW = re.compile(r"<tr>(.*?)</tr>", re.S)


def sh_games(seq, seasons, base=SH):
    url = (f"{base}/teamPage/scheduleRecord/getGameRecord.hs?teamSeq={seq}"
           f"&searchStartGameDate={min(seasons)}-01-01&searchEndGameDate={max(seasons) + 1}-12-31"
           f"&rowSize=300")
    html = fetch(url)
    leagues = re.findall(r'<option value="(\d+)" data-league-year="(\d+)"[^>]*>([^<]+)', html)
    games = []
    for tr in GAME_ROW.findall(html):
        if 'class="versus"' not in tr:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        txt = lambda s: re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip()  # noqa: E731
        when = txt(tds[0])
        teams = re.findall(r'teamSeq=(\d+)"[^>]*>([^<]+)</a>', tr)
        scores = re.findall(r'<span class="score[^"]*">([^<]*)</span>', tr)
        label = re.search(r'<span class="result-label">([^<]*)</span>', tr)
        link = re.search(r'href="(/schedule/getGameRecord\.hs\?[^"]+)"', tr)
        hl = re.search(r'href="(/community/highlight/[^"]+)"', tr)
        if len(teams) < 2:
            continue
        mine = 0 if teams[0][0] == str(seq) else 1
        opp = teams[1 - mine][1].strip()
        sc = [num(s) for s in scores] + [None, None]
        rf, ra = sc[mine], sc[1 - mine]
        if rf is None or ra is None:
            result = "예정"
        else:
            result = "승" if rf > ra else "패" if rf < ra else "무"
        note = label.group(1).strip() if label else ""
        if "기권승" in note:
            result = "승"
        elif "기권패" in note:
            result = "패"
        d = when.split(" ")
        games.append({
            "season": int(d[0][:4]), "date": d[0], "time": d[1] if len(d) > 1 else "",
            "comp": txt(tds[1]), "place": txt(tds[2]), "opp": opp,
            "home": mine == 1, "rf": rf, "ra": ra, "result": result, "note": note,
            "link": base + unescape(link.group(1)) if link else "",
            "highlight": base + unescape(hl.group(1)) if hl else "",
        })
    games = [g for g in games if g["season"] in seasons or is_upcoming(g)]
    return games, leagues, url


def sh_schedule(seq, base=SH, months=4):
    """팀 페이지 '경기 일정' 달력에서 오늘 이후 예정 경기를 읽는다.
    (경기기록 목록에는 아직 안 치른 경기가 안 나오는 리그가 있다.)
    달력은 월별로 경기 있는 날만 표시하고, 날짜를 골라야(POST) 그날 경기 상세가 나온다."""
    url = f"{base}/teamPage/scheduleRecord/getGameSchedule.hs?teamSeq={seq}"
    today = datetime.now().date()
    txt = lambda s: re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip()  # noqa: E731
    games = []
    y, m = today.year, today.month
    for _ in range(months):
        cal = fetch(url, data={"thisYear": y, "thisMonth": f"{m:02d}", "thisDay": "01"})
        days = [int(d) for d in re.findall(
            r'<p class="date">(\d+)</p>\s*<p class="match[^"]*plan', cal)]
        for d in days:
            if datetime(y, m, d).date() < today:
                continue
            html = fetch(url, data={"thisYear": y, "thisMonth": f"{m:02d}", "thisDay": f"{d:02d}"})
            for blk in re.split(r'<div class="team-match">', html)[1:]:
                if 'class="result plan"' not in blk:
                    continue
                info = re.search(r'<div class="match-date">(.*?)</div>', blk, re.S)
                parts = [p.strip() for p in re.split(r"<br\s*/?>", info.group(1))] if info else []
                teams = re.findall(r'teamSeq=(\d+)"[^>]*>.*?<span class="team-name" title="([^"]*)"', blk, re.S)
                if len(teams) < 2 or str(seq) not in (teams[0][0], teams[1][0]):
                    continue
                mine = 0 if teams[0][0] == str(seq) else 1
                lg = re.search(r'<div class="league-info">(.*?)</div>', blk, re.S)
                comp = txt(lg.group(1)).replace(" - ", " / ") if lg else ""
                ly = re.match(r"(\d{4})\s", comp)
                games.append({
                    "season": int(ly.group(1)) if ly else y, "date": f"{y}-{m:02d}-{d:02d}",
                    "time": parts[1] if len(parts) > 1 else "", "comp": comp,
                    "place": txt(parts[2]) if len(parts) > 2 else "", "opp": unescape(teams[1 - mine][1]).strip(),
                    "home": mine == 1, "rf": None, "ra": None, "result": "예정", "note": "",
                    "link": "", "highlight": "",
                })
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return games


def sh_sources(team):
    """기본 사이트(시흥시) + config 의 extra 에 적은 같은 방식(SPOBEE) 사이트들."""
    yield {"base": SH, "teamSeq": team["teamSeq"], "league": team.get("league", "").split(" · ")[0],
           "site": "시흥시야구소프트볼협회"}
    for x in team.get("extra", []):
        if not x.get("base"):  # 유니크플레이 등 다른 방식 사이트는 up_extra 가 맡는다
            continue
        yield {"base": x["base"].rstrip("/"), "teamSeq": x["teamSeq"],
               "league": x.get("league", ""), "site": x.get("site", x["base"])}


def sh_team(team, seasons):
    res = {"games": [], "stats": [], "teamLinks": []}
    for src_site in sh_sources(team):
        base, seq = src_site["base"], src_site["teamSeq"]
        log(f"[{src_site['site']}] {team['name']}")
        res["teamLinks"].append({"label": src_site["league"] or src_site["site"],
                                 "url": f"{base}/teamPage/main/getMain.hs?teamSeq={seq}"})
        try:
            games, leagues, _ = sh_games(seq, seasons, base)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{team['name']} ({src_site['site']}) 경기기록: {e}")
            continue
        res["games"] += games
        log(f"  경기 {len(games)}건")
        try:
            have = {(g["date"], g["opp"]) for g in games}
            sched = [g for g in sh_schedule(seq, base) if (g["date"], g["opp"]) not in have]
            res["games"] += sched
            if sched:
                log(f"  예정 경기 {len(sched)}건 (경기 일정 달력)")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{team['name']} ({src_site['site']}) 경기일정: {e}")
        for lseq, year, label in leagues:
            year = int(year)
            if year not in seasons:
                continue
            comp = re.sub(r"\s*\(\d{4}\)\s*$", "", unescape(label)).strip()
            entry = {"season": year, "comp": comp, "batters": [], "pitchers": []}
            for kind, page in (("bat", "getBatterRecord"), ("pit", "getPitcherRecord")):
                src = (f"{base}/teamPage/scheduleRecord/{page}.hs?teamSeq={seq}"
                       f"&searchYear={year}&searchLowerLeagueSeq={lseq}")
                try:
                    entry["batters" if kind == "bat" else "pitchers"] = sh_players(fetch(src), kind)
                    entry["src_" + kind] = src
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{team['name']} {year} {comp} {kind}: {e}")
            if entry["batters"] or entry["pitchers"]:
                res["stats"].append(entry)
                log(f"  {year} {comp}: 타자 {len(entry['batters'])} / 투수 {len(entry['pitchers'])}")
        # 팀 순위
        for year in sorted({int(y) for _, y, _ in leagues if int(y) in seasons}):
            try:
                lmap = sh_league_map(base, seq, year)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{team['name']} {year} 리그목록: {e}")
                continue
            for lseq, y, label in leagues:
                if int(y) != year or lseq not in lmap:
                    continue
                comp = re.sub(r"\s*\(\d{4}\)\s*$", "", unescape(label)).strip()
                try:
                    st = sh_standings(base, seq, year, lmap[lseq], lseq, comp)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{team['name']} {year} {comp} 순위: {e}")
                    continue
                if st:
                    res.setdefault("standings", []).append(st)
                    log(f"  {year} {comp} 순위: {st['myRank']} / {len(st['rows'])}팀")
    res["teamUrl"] = res["teamLinks"][0]["url"]
    return res


def _select_opts(html, name):
    m = re.search(r'<select[^>]*name="' + name + r'"[^>]*>(.*?)</select>', html, re.S)
    return re.findall(r'<option value="(\d+)"[^>]*>([^<]*)', m.group(1)) if m else []


def sh_league_map(base, seq, year):
    """하위 리그 번호 -> 상위 리그 번호 (순위 페이지는 둘 다 필요)."""
    page = f"{base}/teamPage/scheduleRecord/getBatterRecord.hs?teamSeq={seq}&searchYear={year}"
    out = {}
    for top, _ in _select_opts(fetch(page), "searchTopLeagueSeq"):
        for low, _ in _select_opts(fetch(f"{page}&searchTopLeagueSeq={top}"), "searchLowerLeagueSeq"):
            out[low] = top
    return out


SH_RANK = {"승점": "PTS", "경기": "G", "승": "W", "패": "L", "무": "D", "득점": "RS", "실점": "RA",
           "최근 10경기": "L10", "연속": "STRK"}


def sh_standings(base, seq, year, top, low, comp):
    url = (f"{base}/record/getTeamRankList.hs?leagueCategory=NORMAL&searchYear={year}"
           f"&searchTopLeagueSeq={top}&searchLowerLeagueSeq={low}")
    html = fetch(url)
    head, rows = find_table(tables_of(html), "순위", "팀명", "경기")
    if not head:
        return None
    # 표 행 순서대로 팀 번호 (data-team-seq) 를 읽어 우리 팀을 찾는다.
    body = html[html.find("팀명"):]
    seqs = re.findall(r'class="lnk-go-detail" data-team-seq="(\d+)"', body)
    keys = [SH_RANK.get(re.sub(r"\s*[▼▲]\s*", "", h).strip()) for h in head]
    out, mine = [], None
    for i, r in enumerate(rows):
        if len(r) < len(head) or not r[1]:
            continue
        row = {"section": "", "rank": num(r[0]) or len(out) + 1, "team": r[1],
               "mine": i < len(seqs) and seqs[i] == str(seq)}
        for k, v in zip(keys, r):
            if k:
                row[k] = v if k in ("L10", "STRK") else num(v)
        w, l = row.get("W") or 0, row.get("L") or 0
        row["PCT"] = round(w / (w + l), 3) if w + l else 0.0
        if row["mine"]:
            mine = row
        out.append(row)
    if not mine:
        return None
    return {"season": year, "comp": comp, "group": "", "rows": out, "myRank": f"{mine['rank']}위",
            "src": url, "cols": ["PTS", "G", "W", "D", "L", "PCT", "RS", "RA", "L10", "STRK"]}


# ================================================================ 유니크플레이 (unique-play.com)
# 기록을 보려면 로그인이 필요하다. 이메일·비밀번호는 코드에 쓰지 않고
# 환경변수 UP_EMAIL / UP_PASSWORD (GitHub 에서는 Secrets) 로만 받는다.
# 로그인 정보가 없거나 실패하면 지난번에 저장한 기록(unique_play_cache.json)을 그대로 쓴다.
UP_API = "https://service-api.unique-play.com"
UP_CACHE = BASE / "unique_play_cache.json"


def up_login():
    import os
    email, pw = os.environ.get("UP_EMAIL", "").strip(), os.environ.get("UP_PASSWORD", "")
    if not email or not pw:
        return None
    body = json.dumps({"email": email, "password": pw, "authType": "이메일"}).encode()
    req = urllib.request.Request(UP_API + "/users/authentications", data=body, method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        tok = r.headers.get("access-token")
    if not tok:
        raise RuntimeError("로그인 응답에 토큰이 없습니다")
    return tok.strip('"')


def up_get(tok, path):
    req = urllib.request.Request(UP_API + path, headers={"User-Agent": UA, "Accept": "application/json",
                                                         "Authorization": "Bearer " + tok})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def up_ip(s):
    w, _, f = str(s or "0").partition(".")
    w, f = int(w or 0), int(f or 0)
    return (f"{w} {f}/3" if w else f"{f}/3") if f else str(w)


def up_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


UP_ORDER = {"승점제": ("point", "DESC"), "승률제": ("wrate", "DESC"), "다승제": ("win", "DESC"), "게임차": ("gameDiff", "ASC")}


def up_team(tok, src, seasons):
    """유니크플레이 팀 하나의 경기·선수·순위 기록 (2025·2026 등 config 의 seasons)."""
    T = int(src["teamId"])
    league_url = src.get("url", "https://unique-play.com/league")
    raw, seen = [], set()
    for p in range(1, 60):
        items = up_get(tok, f"/app-team/games?teamId={T}&pageNo={p}&pageSize=10&orderDir=DESC").get("items", [])
        items = [g for g in items if g["id"] not in seen]
        if not items:
            break
        seen.update(g["id"] for g in items)
        raw += items
    today = datetime.now().strftime("%Y-%m-%d")
    raw = [g for g in raw if (g.get("season") or {}).get("year") in seasons or str(g.get("date") or "") >= today]

    games, subs = [], {}
    for g in raw:
        try:
            rec = json.loads(g.get("records") or "{}")
        except ValueError:
            rec = {}
        home = g.get("batLastTeamId") == T
        me, op = (rec.get("batLastTeam"), rec.get("batFirstTeam")) if home else (rec.get("batFirstTeam"), rec.get("batLastTeam"))
        rf, ra = (me or {}).get("score"), (op or {}).get("score")
        st = g.get("gameStatus") or ""
        done = rf is not None and ra is not None and re.search(r"종료|승|패|몰수|기권", st)
        res = ("승" if rf > ra else "패" if rf < ra else "무") if done else             "" if re.search(r"취소|우천|연기|중단", st) else "예정"
        note = "콜드" if "콜드" in st else "몰수" if "몰수" in st else "기권" if "기권" in st else ""
        comp = f"{g.get('leagueName')} / {g.get('subLeagueName')}"
        video = g.get("fullVideoUrl") or ""
        if not re.search(r"youtu\.be/|youtube\.com/watch", video):  # 채널 주소뿐인 경기는 영상 없음
            video = ""
        games.append({"season": g["season"]["year"], "date": g.get("date"), "time": (g.get("time") or "")[:5],
                      "comp": comp + (" 플레이오프" if g.get("playoff") else ""), "place": g.get("stadiumName") or "",
                      "opp": g.get("batFirstTeamName") if home else g.get("batLastTeamName"), "home": home,
                      "rf": rf if done else None, "ra": ra if done else None, "result": res, "note": note,
                      "link": f"https://unique-play.com/game/{g['id']}/boxscore" if done else "",
                      "highlight": video})
        sl = g.get("subLeague") or {}
        if sl.get("id"):
            subs[sl["id"]] = {"sl": sl["id"], "lg": (sl.get("league") or {}).get("id") or src.get("leagueId"),
                              "sid": g["season"]["id"], "year": g["season"]["year"], "comp": comp}

    nos = {}
    for m in up_get(tok, f"/app-team/teams/{T}/members?keyword=&pageNo=1&pageSize=200").get("items", []):
        if m.get("user"):
            nos[m["user"]["id"]] = m.get("number") or ""

    stats, standings = [], []
    for s in sorted(subs.values(), key=lambda x: x["year"]):
        rows, ids = [], set()
        for p in range(0, 30):
            r = up_get(tok, f"/games/records/ranking?teamId={T}&orderBy=havg&orderDir=DESC&pageNo={p}"
                            f"&batter=true&subLeagueId={s['sl']}&seasonYear={s['year']}&regulatedIn=false")
            it = r if isinstance(r, list) else r.get("items", [])
            it = [x for x in it if x["id"] not in ids]
            if not it:
                break
            ids.update(x["id"] for x in it)
            rows += it
        who = lambda r: ((r.get("user") or {}).get("name", ""), nos.get((r.get("user") or {}).get("id"), ""))  # noqa: E731
        batters = []
        for r in rows:
            if not r.get("hgame"):
                continue
            ab = r.get("hab") or 0
            name, no = who(r)
            batters.append({"name": name, "no": no, "AVG": up_num(r.get("havg")), "G": r["hgame"], "PA": r.get("htb") or 0,
                            "AB": ab, "H": r.get("h", 0), "2B": r.get("h2", 0), "3B": r.get("h3", 0), "HR": r.get("hr", 0),
                            "RBI": r.get("rbi", 0), "R": r.get("her", 0), "SB": r.get("sb", 0),
                            "BB": (r.get("hbb") or 0) + (r.get("hibb") or 0), "HBP": r.get("hhitByPitch", 0),
                            "SO": r.get("hso", 0), "CS": r.get("sbo", 0), "SAC": r.get("hsacb", 0), "SF": r.get("hsacf", 0),
                            "GDP": r.get("do", 0), "SLG": round((r.get("totalBaseHit") or 0) / ab, 3) if ab else 0,
                            "OBP": up_num(r.get("obrate")), "OPS": up_num(r.get("ops"))})
        pitchers = []
        for r in rows:
            if not r.get("pgame"):
                continue
            name, no = who(r)
            pitchers.append({"name": name, "no": no, "ERA": up_num(r.get("era")), "G": r["pgame"], "W": r.get("win", 0),
                             "L": r.get("lose", 0), "TBF": r.get("ptb", 0), "NP": r.get("numberOfPitches", 0),
                             "SV": r.get("save", 0), "IP": up_ip(r.get("innings")), "H": r.get("ph", 0), "HR": r.get("phr", 0),
                             "BB": (r.get("pbb") or 0) + (r.get("pibb") or 0), "HBP": r.get("phitByPitch", 0),
                             "SO": r.get("so", 0), "R": r.get("r", 0), "ER": r.get("er", 0), "HLD": r.get("hold", 0)})
        lg_url = f"https://unique-play.com/league/{s['lg']}" if s.get("lg") else league_url  # 대회가 속한 리그 페이지
        stats.append({"season": s["year"], "comp": s["comp"], "batters": batters, "pitchers": pitchers,
                      "src_bat": lg_url, "src_pit": lg_url})

        try:
            rule = (up_get(tok, f"/rules?seasonId={s['sid']}") or {}).get("rankingMethod") or "승률제"
        except Exception:  # noqa: BLE001
            rule = "승률제"
        ob, od = UP_ORDER.get(rule, UP_ORDER["승률제"])
        rk = up_get(tok, f"/games/records/team-ranking?leagueId={s['lg']}&subLeagueId={s['sl']}&seasonId={s['sid']}"
                         f"&orderBy={ob}&orderDir={od}&regulatedIn=false") or []
        srows = [{"section": "", "rank": i + 1, "team": (t.get("team") or {}).get("name"),
                  "mine": (t.get("team") or {}).get("id") == T, "PTS": t.get("point"), "G": t.get("game"),
                  "W": t.get("win"), "L": t.get("lose"), "D": t.get("draw"),
                  "PCT": round(up_num(t.get("wrate")) / 100, 3), "RS": t.get("her"), "RA": t.get("r")}
                 for i, t in enumerate(rk)]
        mine = next((r for r in srows if r["mine"]), None)
        standings.append({"season": s["year"], "comp": s["comp"], "group": "", "groups": [], "rows": srows,
                          "myRank": f"{mine['rank']}위" if mine else "", "src": lg_url,
                          "cols": (["PTS"] if rule == "승점제" else []) + ["G", "W", "D", "L", "PCT", "RS", "RA"]})
    return {"games": games, "stats": stats, "standings": standings,
            "teamLinks": [{"label": src.get("label", "유니크플레이"), "url": league_url}] + list(src.get("links") or [])}


def up_extra(team, seasons):
    """config 의 extra 중 유니크플레이 항목을 가져온다. 실패하면 저장해 둔 기록을 쓴다."""
    srcs = [x for x in team.get("extra", []) if x.get("site") == "unique-play"]
    if not srcs:
        return []
    cache = json.loads(UP_CACHE.read_text(encoding="utf-8")) if UP_CACHE.exists() else {}
    tok = None
    try:
        tok = up_login()
        if not tok:
            log("  유니크플레이: 로그인 정보(UP_EMAIL/UP_PASSWORD)가 없어 저장된 기록을 씁니다")
    except Exception as e:  # noqa: BLE001
        errors.append(f"{team['name']} 유니크플레이 로그인 실패: {e}")
    out = []
    for src in srcs:
        key = str(src["teamId"])
        data = None
        if tok:
            try:
                data = up_team(tok, src, seasons)
                cache[key] = data
                log(f"  유니크플레이 {src.get('label')}: 경기 {len(data['games'])}")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{team['name']} 유니크플레이: {e}")
        data = data or cache.get(key)
        if data:  # 링크는 항상 config 기준 (저장된 기록을 쓸 때도)
            data = {**data, "teamLinks": [{"label": src.get("label", "유니크플레이"), "url": src.get("url", "https://unique-play.com/league")}] + list(src.get("links") or [])}
        out.append(data)
    if tok:
        UP_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return [d for d in out if d]


# ================================================================ 공개용 사이트 (GitHub Pages)
def build_site(out, js):
    """docs/ 폴더에 공개용 페이지를 만든다. GitHub Pages 가 이 폴더를 그대로 보여준다."""
    docs = BASE / "docs"
    docs.mkdir(exist_ok=True)
    page = (BASE / "index.html").read_text(encoding="utf-8")
    names = " · ".join(t["name"] for t in out["teams"])
    title = out.get("owner") or "야구 기록실"
    desc = f"{names} 경기기록·선수기록 (업데이트 {out['updated']})"
    esc = lambda s: s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")  # noqa: E731
    page = page.replace('<meta charset="utf-8">\n', "", 1)
    head = ("<!doctype html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
            f'<meta property="og:type" content="website">\n'
            f'<meta property="og:title" content="{esc(title)}">\n'
            f'<meta property="og:description" content="{esc(desc)}">\n'
            f'<meta name="description" content="{esc(desc)}">\n')
    # index.html 의 <style> 이 끝나는 곳까지를 head 로, 나머지를 body 로 감싼다.
    # 데이터가 바뀔 때마다 주소를 바꿔, 브라우저에 남은 옛 기록 대신 새 기록을 읽게 한다.
    # 기록 내용이 조금이라도 바뀌면 주소가 바뀌어, 브라우저가 예전 파일을 쓰지 않는다
    ver = hashlib.md5(js.encode("utf-8")).hexdigest()[:10]
    page = page.replace('<script src="data.js"></script>', f'<script src="data.js?v={ver}"></script>')
    page = page.replace('fetch("data.json")', f'fetch("data.json?v={ver}")')
    # 그림 파일도 바뀌면 바로 보이도록 파일 내용으로 버전을 붙인다
    def _img_ver(m):
        f = BASE / m.group(1)
        return m.group(1) + (f"?v={hashlib.md5(f.read_bytes()).hexdigest()[:8]}" if f.is_file() else "")
    page = re.sub(r"(img/[\w.-]+\.(?:svg|png))", _img_ver, page)
    cut = page.index("</style>") + len("</style>")
    html = head + page[:cut] + "\n</head>\n<body>\n" + page[cut:] + "\n</body>\n</html>\n"
    (docs / "index.html").write_text(html, encoding="utf-8")
    (docs / "data.js").write_text("window.BASEBALL_DATA = " + js + ";\n", encoding="utf-8")
    (docs / "data.json").write_text(js, encoding="utf-8")
    (docs / ".nojekyll").write_text("", encoding="utf-8")
    # 로고 등 그림 파일 (img/ → docs/img/)
    if (BASE / "img").is_dir():
        (docs / "img").mkdir(exist_ok=True)
        for f in (BASE / "img").iterdir():
            if f.is_file():
                (docs / "img" / f.name).write_bytes(f.read_bytes())


# ================================================================ 안전장치
# 리그 사이트나 앱이 바뀌어 기록을 못 읽거나 이상하게 읽으면, 그 시즌은 지난번 기록을 그대로 쓴다.
# 홈페이지 형식(index.html 이 읽는 항목)은 항상 같게 유지된다.
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def is_upcoming(g):
    """아직 치르지 않은 오늘 이후 경기 (팀 카드의 '다음 경기')."""
    return g.get("result") == "예정" and str(g.get("date") or "") >= datetime.now().strftime("%Y-%m-%d")


def ok_game(g):
    return (isinstance(g, dict) and DATE_RE.match(str(g.get("date", ""))) and str(g.get("opp") or "").strip()
            and g.get("result") in ("승", "패", "무", "예정", "")
            and all(g.get(k) is None or _is_num(g.get(k)) for k in ("rf", "ra")))


def ok_stat(s):
    players = (s.get("batters") or []) + (s.get("pitchers") or [])
    return (str(s.get("comp") or "").strip() and players
            and all(str(p.get("name") or "").strip() and _is_num(p.get("G")) for p in players))


def ok_standing(s):
    rows = s.get("rows") or []
    return (str(s.get("comp") or "").strip() and rows and any(r.get("mine") for r in rows)
            and all(str(r.get("team") or "").strip() for r in rows) and isinstance(s.get("cols"), list))


def guard_team(new, prev, seasons):
    """새로 읽은 기록이 지난번보다 줄었거나 형식이 깨졌으면 시즌별로 지난 기록을 되살린다."""
    if not prev:
        return new
    name, notes = new.get("name"), []
    for key, ok in (("games", ok_game), ("stats", ok_stat), ("standings", ok_standing)):
        new_items = [x for x in new.get(key) or [] if ok(x)]
        bad = len(new.get(key) or []) - len(new_items)
        merged = []
        # 예정 경기는 취소·연기로 사라질 수 있으니 개수 비교에서 빼고 항상 새것을 쓴다
        sched = [x for x in new_items if key == "games" and x.get("result") == "예정"]
        new_items = [x for x in new_items if x not in sched]
        for y in seasons:
            n = [x for x in new_items if x.get("season") == y]
            p = [x for x in prev.get(key) or [] if x.get("season") == y and x.get("result") != "예정"]
            if len(n) < len(p):  # 경기·대회 수는 시즌 중에 줄어들지 않는다
                notes.append(f"{y} {dict(games='경기기록', stats='선수기록', standings='팀 순위')[key]}")
                merged += p
            else:
                merged += n
        merged += [x for x in sched if x.get("season") in seasons or is_upcoming(x)]
        if bad:
            log(f"  [안전장치] {name} {key}: 형식이 맞지 않는 항목 {bad}개 제외")
        new[key] = merged
    for k in ("teamLinks", "teamUrl"):
        if not new.get(k) and prev.get(k):
            new[k] = prev[k]
    if notes:
        errors.append(f"{name}: 새 기록을 읽지 못해 이전 기록 유지 ({', '.join(notes)})")
    return new


# ================================================================ 메인
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


def alb_reachable():
    """안양리그 사이트 첫 화면이 열리는지 본다 (GitHub 서버에서는 막혀 있다)."""
    try:
        return bool(fetch(f"{ALB}/", "cp949", tries=2))
    except Exception as e:  # noqa: BLE001
        log(f"[안양리그] 접속 불가: {e}")
        return False


def item_from(x, team):
    """기록 항목이 어느 사이트에서 왔는지 (alb / up). 예전 기록은 주소·대회 이름으로 판단."""
    if x.get("from"):
        return x["from"]
    links = " ".join(str(x.get(k) or "") for k in ("link", "src", "src_bat", "src_pit"))
    if "unique-play.com" in links:
        return "up"
    ups = [e.get("label", "").split(" · ")[-1] for e in team.get("extra", []) if e.get("site") == "unique-play"]
    return "up" if any(u and str(x.get("comp", "")).startswith(u) for u in ups) else "alb"


def main():
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    seasons = [int(s) for s in cfg.get("seasons", [datetime.now().year])]
    out = {"owner": cfg.get("owner", ""), "myName": cfg.get("myName", ""), "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
           "seasons": sorted(seasons, reverse=True), "teams": [], "errors": errors}
    try:  # 지난번에 저장한 기록 (안전장치용)
        prev = {x["id"]: x for x in json.loads((BASE / "data.json").read_text(encoding="utf-8"))["teams"]}
    except Exception:  # noqa: BLE001
        prev = {}
    alb_ok = None  # 안양리그 사이트에 접속되는지 (한 번만 확인)
    for t in cfg["teams"]:
        base = {k: t.get(k) for k in ("id", "name", "site", "league", "division", "seasonInfo") if t.get(k) is not None}
        p = prev.get(t["id"]) or {}
        if t["site"] == "alb" and alb_ok is None:
            alb_ok = alb_reachable()
        if t["site"] == "alb" and not alb_ok:
            # 안양리그 사이트는 해외(GitHub 서버) 접속을 막는다 → 마지막으로 국내(PC)에서 가져온 기록을 그대로 쓴다
            log(f"[안양리그] {t['name']}: 사이트에 접속할 수 없어 지난 기록 유지 (PC 에서 업데이트 필요)")
            data = {k: [x for x in p.get(k) or [] if item_from(x, t) == "alb"] for k in ("games", "stats", "standings")}
            data.update({k: p[k] for k in ("roster", "rosterUrl", "teamUrl") if p.get(k)})
            data["teamLinks"] = [x for x in p.get("teamLinks") or [] if "unique-play" not in str(x.get("url"))][:1]
            data["albUpdated"] = p.get("albUpdated")
            if not IN_ACTIONS:
                errors.append(f"{t['name']}: 안양리그 사이트에 접속할 수 없어 지난 기록을 보여줍니다")
        elif t["site"] == "unique-play":
            # 유니크플레이(수원베이스볼리그 등) 만 쓰는 팀: config 의 extra 항목에서 가져온다
            data = {"games": [], "stats": [], "standings": [], "teamLinks": []}
            for ex in up_extra(t, seasons):
                for k in ("games", "stats", "standings", "teamLinks"):
                    data[k] += ex.get(k) or []
            if data["teamLinks"]:
                data["teamUrl"] = data["teamLinks"][0]["url"]
        else:
            try:
                data = alb_team(t, seasons) if t["site"] == "alb" else sh_team(t, seasons)
                if t["site"] == "alb":
                    data["albUpdated"] = out["updated"]
            except Exception as e:  # noqa: BLE001
                errors.append(f"{t['name']}: {e}")
                data = {"games": [], "stats": []}
        if t["site"] != "unique-play":
            # 다른 리그 사이트를 쓰는 팀도 유니크플레이 리그(예: Edge 의 2027 의왕리그)를 config 의 extra 로 더한다
            for k in ("games", "stats", "standings"):
                for x in data.get(k) or []:
                    x["from"] = "alb" if t["site"] == "alb" else t["site"]
            for ex in up_extra(t, seasons):
                for k in ("games", "stats", "standings"):
                    for x in ex.get(k) or []:
                        x["from"] = "up"
                if not data.get("teamLinks"):
                    data["teamLinks"] = [{"label": t.get("league", "원본"), "url": data.get("teamUrl")}]
                data["games"] += ex["games"]
                data["stats"] += ex["stats"]
                data["standings"] = data.get("standings", []) + ex["standings"]
                data["teamLinks"] += ex["teamLinks"]
        team = guard_team({**base, **data}, prev.get(t["id"]), seasons)
        team["games"].sort(key=lambda g: (g["date"], g.get("time", "")), reverse=True)
        out["teams"].append(team)

    js = json.dumps(out, ensure_ascii=False, indent=1)
    (BASE / "data.json").write_text(js, encoding="utf-8")
    (BASE / "data.js").write_text("window.BASEBALL_DATA = " + js + ";\n", encoding="utf-8")
    build_site(out, js)
    log(f"\n완료: {out['updated']}  → data.js, docs/ 저장")
    if errors:
        log("주의 - 일부 항목을 가져오지 못했습니다:")
        for e in errors:
            log("  - " + e)
        return 1  # GitHub Actions 가 '실패'로 표시하고 메일로 알려준다 (기록은 저장됨)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
