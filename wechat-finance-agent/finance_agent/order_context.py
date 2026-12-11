"""在同一供应商的已导入消息中查找订单线索，区分直接关联和人工候选。"""

from datetime import datetime
import re

from .store import PROCESSABLE_MESSAGE

ORDER = re.compile(
    r"(?:订单号?|訂單號?|单号|單號|编号|編號|(?:booking|order)\s*(?:no\.?|id|#))"
    r"\s*[:：#]?\s*([A-Z0-9][A-Z0-9_-]{2,39})(?![A-Z0-9_-])"
    r"|(?<![A-Z0-9_-])([A-Z]{1,8}-[0-9]{2,}[A-Z0-9-]*)(?![A-Z0-9_-])", re.I | re.ASCII)
FOLLOWUP = re.compile(r"改|取消|加位|加人|加車|加车|减位|減位|退[款費费]|已付|已收款|转了|轉了|这单|這單|那单|嗰單|剛才|刚才")
BOOKING = re.compile(r"发单|發單|下单|落單|落单|訂位|订位|已留位|预订|預訂|已确认|已確認")
QUESTION = re.compile(r"[?？]|有冇|有无|有無|要唔要|得唔得|可否|能否|可以吗|可以嗎|是否|係咪")
DAY = re.compile(r"(?<!\d)(?:(\d{4})[-/年])?(\d{1,2})[月/-](\d{1,2})(?:日|号|號)?(?!\d)")
CLOCK = re.compile(r"(?<!\d)(上午|下午|晚上)?\s*(\d{1,2})(?:[:：](\d{2})|[点點时時](半|\d{1,2}分?)?)(?!\d)")
COLUMNS = "id, source_id, message_time, sender_username, message_type, content"


def order_tokens(text):
    for match in ORDER.finditer(text):
        token = match[1] or match[2]
        prefix = text[max(0, match.start() - 12):match.start()]
        if not match[1] and re.search(r"(?:车牌|車牌|航班|班次|團號|团号|電話|电话|票号|票號)\s*[:：]?\s*$", prefix):
            continue
        if re.search(r"\d", token):
            yield token


def order_numbers(text):
    return {token.upper() for token in order_tokens(text)}


def affected_numbers(text):
    """同一条通知里，有时会另外列出保持原样的订单。"""
    clauses = re.split(r"[，,。；;\n]", text)
    return order_numbers("，".join(c for c in clauses if not re.search(
        r"原[样樣]|照[旧舊]|保持不[变變]|不[变變]|[维維]持原", c)))


def slot(message):
    """日期和场次须同时明确；结果只用于提示候选，不作为订单证据。"""
    text = message["content"].split("\n引用：", 1)[0]
    days, times = list(DAY.finditer(text)), list(CLOCK.finditer(text))
    if len(days) != 1 or len(times) != 1:
        return None
    year, month, day = days[0].groups()
    if not year and "月" not in days[0][0]:
        if int(month) <= 12 and int(day) <= 12:
            return None  # 4/5 的日月顺序不明确，不能据此缩小候选范围。
        if int(month) > 12:
            month, day = day, month
    period, hour, minute, fraction = times[0].groups()
    h = int(hour)
    if period in ("下午", "晚上") and h < 12:
        h += 12
    try:
        return datetime(int(year or message["time_hk"][:4]), int(month), int(day), h,
                        int(minute or ("30" if fraction == "半" else (fraction or "0").rstrip("分"))))
    except ValueError:
        return None


def find_history(conn, supplier, current, render):
    history = {}
    links = {}
    for message in current:
        own, _, quoted = message["content"].partition("\n引用：")
        tokens = affected_numbers(own)
        quote = quoted.strip()
        # 简短应答或已遮蔽片段不足以锁定原单。
        exact_quote = 6 <= len(quote) <= 500 and "[已遮蔽]" not in quote
        moment = slot(message)
        followup = bool(FOLLOWUP.search(own))
        if not (tokens or exact_quote or followup):
            continue
        sql = (f"SELECT {COLUMNS} FROM inbox WHERE supplier_code=? AND id<? AND message_time<=? "
               f"AND {PROCESSABLE_MESSAGE}")
        params = [supplier, message["id"], int(datetime.fromisoformat(message["time_hk"]).timestamp())]
        conditions = []
        for token in sorted(tokens):
            conditions.append("instr(upper(content),?)>0")
            params.append(token)
        if exact_quote:
            conditions.append("instr(content,?)>0")
            params.append(quote)
        if conditions:
            sql += " AND (" + " OR ".join(conditions) + ")"
        else:
            # 无单号的操作在最近三天内找候选；不凭同群或相邻发言自动归单。
            sql += " AND message_time>=?"
            params.append(params[2] - 3 * 86400)
        matches = []
        for row in conn.execute(sql + " ORDER BY message_time DESC,id DESC LIMIT 240", params):
            rendered = render(row, None)
            original = rendered["content"].partition("\n引用：")[0].strip()
            numbers = order_numbers(original)
            direct = bool(len(tokens) == 1 and numbers == tokens)
            quoted_match = exact_quote and original == quote
            candidate = (not conditions and not QUESTION.search(original)
                         and (numbers or BOOKING.search(original))
                         and (moment is None or slot(rendered) == moment))
            if direct or quoted_match or candidate:
                matches.append((row, direct, quoted_match))
            if len(matches) == 4:
                break
        if not matches:
            continue
        exact = (all(item[1] for item in matches) or
                 (len(matches) == 1 and matches[0][2] and not tokens))
        selected = [item[0] for item in matches[:3]]
        links[message["id"]] = {"kind": "exact" if exact else "candidates",
                                "ids": [row["id"] for row in selected]}
        history.update({row["id"]: row for row in selected})
    return history, links
