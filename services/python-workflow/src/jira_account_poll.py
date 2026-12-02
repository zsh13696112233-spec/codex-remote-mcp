"""一次中央账号查询按 SOP 的领取条件还原各任务候选。"""
import re
from collections import defaultdict

from jira_http import JiraHttpError
from jira_runtime import excluding_query


# 与配置中心允许保存的项目、状态、经办人、处理角色和工单类型条件一致。
_ATOM = r'''(?:"(?:\\["\\]|[^"\\])+"|'(?:\\['\\]|[^'\\])+'|[\w-]+)'''
_SELECTION = rf'(?:=\s*{_ATOM}|IN\s*\(\s*{_ATOM}(?:\s*,\s*{_ATOM})*\s*\))'
_RULE = re.compile(
    rf'project\s*=\s*({_ATOM})\s+AND\s+status\s*({_SELECTION})'
    rf'\s+AND\s+assignee\s*=\s*currentUser\(\s*\)'
    rf'(?:\s+AND\s+"处理角色"\s*({_SELECTION}))?'
    rf'(?:\s+AND\s+issuetype\s*({_SELECTION}))?', re.I)


def values(clause):
    if not clause:
        return set()
    raw = re.sub(r'^\s*(?:=|IN\s*\()', '', clause, flags=re.I)
    return {re.sub(r'\\(.)', r'\1', atom[1:-1] if atom[0] in ('"', "'") else atom).casefold()
            for atom in re.findall(_ATOM, raw)}


def search_pages(client, query, developer, limit, *, routing=None):
    found = {}
    while True:
        jql = excluding_query(query, list(found))
        page = client.search(jql, developer) if routing is None else client.search(jql, developer, routing=routing)
        if not page:
            return found
        if found.keys() & page.keys() or len(found) + len(page) > limit:
            raise ValueError('采集超过工单数量上限或分页未前进，请缩小 SOP 查询范围。')
        found.update(page)


def account_results(client, queries):
    """单条件直接采用 Jira 的结果；同账号的结构化条件组成一次分页查询。"""
    queries = list(dict.fromkeys(queries))
    parsed = {q: _RULE.fullmatch(q) for q in queries}
    rules = {q: tuple(values(clause) for clause in m.groups()) for q, m in parsed.items() if m}
    results = {q: {} for q in queries}
    if len(rules) > 1:
        developer, role = client.routing_fields(any(rule[2] for rule in rules.values()))
    else:
        try:
            developer = client.developer_field()
        except JiraHttpError:
            developer = None

    # 历史和直接 API 调用允许 Jira 原生 JQL，继续交由 Jira 判断。
    for query in queries:
        if len(rules) <= 1 or query not in rules:
            results[query] = search_pages(client, query, developer, 1000)
    if len(rules) > 1:
        union = ' OR '.join(f'({q})' for q in rules)
        items = search_pages(client, union, developer, 1000 * len(rules),
                             routing=('project', 'status', role, 'issuetype'))
        for key, (title, people, details, attributes) in items.items():
            matched = False
            for query, rule in rules.items():
                if all(not allowed or allowed & actual for allowed, actual in zip(rule, attributes)):
                    matched = True
                    results[query][key] = (title, people, details)
                    if len(results[query]) > 1000:
                        raise ValueError('单个 SOP 采集超过 1000 项，请缩小查询范围。')
            if not matched:
                raise ValueError('工单字段无法匹配账号查询中的领取条件，请核对 Jira 字段。')
    return results


def conflicting_sops(rows, queries, results):
    """同一 SOP 下任务共享结果；跨 SOP 重叠仅隔离命中的工单。"""
    owners = defaultdict(dict)
    for row in rows:
        query = queries[row['request_id']]
        for key in results[query]:
            owners[key][row['sop_id'] or query] = row['sop_name'] or row['name']
    return {key: sorted(sops.values()) for key, sops in owners.items() if len(sops) > 1}
