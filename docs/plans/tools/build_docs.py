"""从本目录的 DDL 生成数据字典和 Mermaid ER 图，再生成本地阅读页。"""
from html import escape
from io import StringIO
from pathlib import Path
from urllib.parse import unquote
import csv
import json
import re
import struct

DIR = Path(__file__).resolve().parents[1]
FIG = DIR / 'diagrams'
SQL = DIR / 'database' / 'schema.mysql.sql'


def read(path):
    return path.read_text(encoding='utf-8-sig')


def write(path, content):
    if not path.exists() or read(path) != content:
        path.write_text(content, encoding='utf-8', newline='\n')


def parse_model(sql):
    # 仅解析本项目约定的逐行 DDL 格式。结构变化时拒绝静默漏掉约束。
    sql = sql.replace(chr(96), '"')
    tables, domains = {}, {}
    create = r'-- (\d+)\. (.+?)\nCREATE TABLE "(\w+)" \(\n(.*?)\n\) ENGINE=[^\n]+? COMMENT=\'([^\']+)\';'
    for number, domain, name, body, title in re.findall(create, sql, re.S):
        domains[number] = domain
        table = tables[name] = dict(title=title, domain=number, fields={}, pk=[], unique=[], index=[], checks=[], fk=[])
        for line in body.splitlines():
            line = line.strip().removesuffix(',')
            field = re.fullmatch(r'"(\w+)" ([A-Z]+(?:\([\d,]+\))?(?: UNSIGNED)?) (.+?) COMMENT \'([^\']+)\'', line)
            if field:
                col, typ, options, label = field.groups()
                default = re.search(r' DEFAULT (\S+)', options)
                generated = re.search(r'GENERATED ALWAYS AS \((.+)\) STORED', options)
                table['fields'][col] = dict(type=typ, nullable='NOT NULL' not in options, label=label,
                    default=default[1] if default else None, auto='AUTO_INCREMENT' in options,
                    expr=generated[1] if generated else None)
            elif line.startswith('CONSTRAINT '):
                table['checks'].append(re.fullmatch(r'CONSTRAINT "[^"]+" CHECK \((.+)\)', line)[1])
            else:
                key = re.fullmatch(r'(PRIMARY KEY|UNIQUE KEY|KEY)(?: "\w+")? \(([^)]+)\)', line)
                if not key:
                    raise ValueError(line)
                names = re.findall(r'"(\w+)"', key[2])
                if key[1] == 'PRIMARY KEY':
                    table['pk'] = names
                else:
                    table['unique' if key[1] == 'UNIQUE KEY' else 'index'].append(names)
    for child, body in re.findall(r'ALTER TABLE "(\w+)"\n(.*?);', sql, re.S):
        for line in body.splitlines():
            foreign = re.fullmatch(r'ADD CONSTRAINT "(\w+)" FOREIGN KEY \((.+)\) REFERENCES "(\w+)" \((.+)\),?', line.strip())
            if not foreign:
                raise ValueError(line)
            key, src, parent, dst = foreign.groups()
            a, b = (re.findall(r'"(\w+)"', group) for group in (src, dst))
            tab, ref = tables[child], tables[parent]
            if len(a) != len(b) or b not in [ref['pk'], *ref['unique']]:
                raise ValueError(key)
            if any(tab['fields'][s]['type'] != ref['fields'][d]['type'] for s, d in zip(a, b)):
                raise ValueError(key)
            optional = any(tab['fields'][s]['nullable'] for s in a)
            single = any(set(k).issubset(a) for k in [tab['pk'], *tab['unique']])
            tab['fk'].append(dict(src=a, parent=parent, dst=b, optional=optional, single=single))
    checks = {'CREATE TABLE ':len(tables), ' FOREIGN KEY ':sum(len(t['fk']) for t in tables.values()),
              ' CHECK (':sum(len(t['checks']) for t in tables.values()),
              ' UNIQUE KEY ':sum(len(t['unique']) for t in tables.values()),
              ' PRIMARY KEY ':sum(bool(t['pk']) for t in tables.values()),
              ' COMMENT \'':sum(len(t['fields']) for t in tables.values())}
    for needle, actual in checks.items():
        if not actual or sql.count(needle) != actual:
            raise ValueError((needle, actual, sql.count(needle)))
    return tables, domains


def flags(tab, col):
    result = []
    if col in tab['pk']:
        result.append('PK')
    if any(col in fk['src'] for fk in tab['fk']):
        result.append('FK')
    if [col] in tab['unique']:
        result.append('UK')
    return result


def code(value):
    return chr(96) + value + chr(96)


def key_text(cols):
    return '(' + ', '.join(cols) + ')'


def dictionary(tables, domains):
    n = sum(len(t['fields']) for t in tables.values())
    result = ['# 物理数据字典', '', '[项目首页](../../README.md) · [数据库设计](./05-数据库设计.md) · [ER 图](./diagrams/README.md) · [DDL](./database/schema.mysql.sql)', '',
        f'由建表草案生成，共 {len(tables)} 张表、{n} 个字段，含生成列。末尾列出两个核对视图。请修改 SQL 后重新生成本文件。', '',
        '商家端迁移 `0032_merchant` 增加 `merchant_account`、`merchant_shop`、`merchant_user`、`merchant_order`、`merchant_refund_item` 和 `catalog_item.original_sku`、`sales_order.logistics_at`。迁移 `0033_merchant_identity` 新增 `merchant_order.source_order_id` 及其店铺内唯一约束。迁移 `0034_opening` 新增 `opening_stock`、`business_settings` 的期初开关及完成时刻，以及 `merchant_order` 的退款时点、打包依据和来源金额。字段、唯一约束与权限统计见[数据库设计](./05-数据库设计.md)。下方建表草案未包含这些增量。', '',
        '应用库以 Alembic 迁移为准。批次归属、跌价生效份额、剩余成本及入库费用分摊精度见 [数据库设计](./05-数据库设计.md)。迁移 `0016` 补充费用单更正和冲销的成本版本。迁移 `0017` 为 `report_confirmation` 补充 `scope_key` 和 `preview_version`，按发布版本及店铺范围记录确认。', '',
        '应用库的盘点快照、退回记录、原批次来源和迟到订单核对上下文由后续迁移补充。迁移 `0008` 和 `0009` 扩充取消来源及跌价金额精度。迁移 `0010` 新增 `provision_checkpoint`、`business_settings.provision_start_on` 和 `cancel_source.provision_layers`，扩充转销及恢复金额精度。见[数据库设计中的迁移说明](./05-数据库设计.md)。', '',
        '付款时间更正沿用订单版本的 `time_change_mode` 与复核字段。订单头的 `paid_at` 保存生效时点，财务金额和出库商品继续引用原入账版本。数量流水以 `sale_time_reverse`、`sale_time_repost` 成对登记，见[销售与库存](./03-销售与库存.md)。', '',
        '非退款明细更正在 `sales_order_revision` 留存原版本、来源和仓库复核结果。过账后以库存生效版本重放 FIFO，每个受影响商品只登记非零的 `sale_detail_delta`，原出库和旧分配仍可追溯。', '',
        '仅改整单金额时以 `amount_amended` 追加订单财务版本，保留原币和冻结的库存拆分。新财务版保存按实际正价件数分摊的金额，原出库、缺口及 FIFO 仍由原库存生效版本引用。', '',
        '迁移 `0023_refund_correction_reason.py` 在 `sales_refund_revision` 增加可空字段 `correction_reason VARCHAR(500)`。更正使用同一退款编号及新版本，旧版金额、日期和商品份额继续保留。', '',
        '迁移 `0024_refund_reversal.py` 允许退款版本和订单退款核对进度采用 `reversed`。冲销版保留核对金额，以 `correction_reason` 保存原因。报表仅汇总当前 `confirmed` 版本，历史商品份额仍可追溯。', '',
        '迁移 `0025_refund_flag_review.py` 为订单增加 `source_refund_state`，为订单事实版本增加 `refund_review_context`。精致撤回标记触发财务复核，按独立订单版本保存证据和决定。', '',
        "迁移 `0026_super_admin.py` 为 `role` 增加 `system_admin BOOLEAN NOT NULL DEFAULT 0`。约束仅允许启用的 `system-super-admin` 角色标记为系统管理员。账号仍通过 `user_role` 显式绑定。", '',
        "迁移 `0027_store_display_alias.py` 为 `store` 增加可空的 `display_alias VARCHAR(192)`，用于工作台的本地显示名称。精致店铺匹配仍取 `entity_id`、`platform` 和 `external_store_id`。内部 SKU 复用 `product.local_sku`，由 `settings.catalog.local_sku` 审计动作记录前后值，批次、销售组件和来源映射使用 `product.id`。", '',
        "迁移 `0028_catalog_management.py` 注册 `catalog.link.manage` 全局权限和 `sales.sku_rule.manage` 店铺权限。工作台使用已有的 `product`、`catalog_link`、`sku_rule` 和 `sku_component` 表。关联、创建销售 SKU 规则和更正规则分别记录 `settings.catalog.link`、`settings.catalog.sales_sku` 和 `settings.catalog.sales_sku.revise` 审计动作。旧单补同步使用 `sync_issue.attempts` 与 `next_retry_at` 记录退避。", '',
        "迁移 `0029_catalog_auto_link.py` 为 `business_settings` 新增默认关闭的 `catalog_auto_link`。`catalog_item` 的 `source_identity` 保存同步取得的原始标识，`match_specification` 保存分项规格，`match_conflict` 和 `match_conflict_details` 标记来源冲突并保存核对摘要。实物的 `catalog_spec_evidence` 保存独立规格、资料类型与记录引用。新表 `catalog_origin_evidence` 按 `source_account_id + source_key` 唯一约束来源，保存指向实物商品的外键和核实依据。`catalog_link.review_context` 保存复核所用的原关联、冲突版本及依据。首次确认、自动写入和人工复核分别记录 `settings.catalog.auto.confirm`、`settings.catalog.link.auto` 和 `settings.catalog.link.review`。", '',
        "迁移 `0030_catalog_code_ambiguity.py` 为 `catalog_item` 新增 `code_ambiguous`，记录完整目录响应中编码重复或无法核验的状态。自动关联同时检查历史目录中同账号同编码的多条记录。`settings.catalog.bootstrap` 的审计数据记录源账号、已应用的文件指纹及原始标识到实物商品 ID 的对应关系。首批自动依据保存登记记录 ID，预览和确认使用同一核验方式。", '',
        "迁移 `0031_catalog_order_sku.py` 添加 `catalog_order_sku`。复合主键为 `source_account_id`、`store_id`、`sales_sku`，`item_id` 外键指向 `catalog_item.id`。`confirmed_new` 记录已核实为新品且首单可以触发建档的决定。`settings.catalog.order_sku` 记录核实操作。商品 ID 和每份实物件数仍分别由目录关联和销售规则提供。", '',
        '整单金额与退款冲突沿用订单事实版本的 `refund_review_context`。独立保留候选金额、原销售版本、退款核对结果和生效财务版，库存生效版本继续引用原出库。', '',
        'PK 和 FK 标记参与主键或外键的字段，UK 仅标记单列唯一键。复合字段必须按照表后所列顺序一同使用。无默认值的必填项由业务显式提供，允许空值且未指定默认值的字段默认空。', '']
    for number, title in domains.items():
        result += [f'## {number}　{title}', '', f'[本组关系图源文件](./diagrams/domain-{int(number):02}.mmd)', '']
        for name, t in tables.items():
            if t['domain'] != number:
                continue
            result += [f"### {t['title']} · {name}", '', '| 字段 | 类型 | 可空 | 默认或生成 | 键 | 业务含义 |',
                       '| --- | --- | --- | --- | --- | --- |']
            for col, info in t['fields'].items():
                default = code(info['default']) if info['default'] else ('NULL' if info['nullable'] else '—')
                default = '自增' if info['auto'] else ('生成列' if info['expr'] else default)
                result.append('| ' + ' | '.join([code(col), code(info['type']), '是' if info['nullable'] else '否', default,
                    ' / '.join(flags(t, col)) or '—', info['label']]) + ' |')
            result += ['', '- 主键 ' + code(key_text(t['pk']))]
            for title2, kind in [('唯一键', 'unique'), ('普通索引', 'index')]:
                if t[kind]:
                    result.append('- ' + title2 + ' ' + '、'.join(code(key_text(a)) for a in t[kind]))
            for fk in t['fk']:
                result.append('- 外键 ' + code(key_text(fk['src'])) + ' → ' + code(fk['parent'] + key_text(fk['dst'])))
            for field, info in t['fields'].items():
                if info['expr']:
                    result.append('- 生成列 ' + code(field) + ' 取 ' + code(info['expr']))
            for check in t['checks']:
                result.append('- 检查 ' + code(check))
            result.append('')
    result += ['## 当前结存核对视图', '', '### 未补销售缺口 · open_shortage', '',
        '每个当前缺口一行，保留已补齐的零余额。未补数为负须排查超分配，领料或采购补缺只选正余额。', '',
        '| 字段 | 类型 | 含义 |','| --- | --- | --- |',
        '| §shortage_id§、§product_id§、§component_id§ | BIGINT UNSIGNED | 缺口、商品和销售拆分行 |',
        '| §paid_at§、§initial_qty§ | DATETIME(6)、INT | 付款时间和原始缺口 |',
        '| §matched_qty§、§cancelled_qty§、§unmatched_qty§ | 精确整数聚合值 | 有效匹配、已确认且未冲销的取消、剩余缺口 |',
        '', '### 当前结存 · stock_balance', '', '每个实物商品一行，包含无流水商品。', '',
        '| 字段 | 类型 | 含义 |','| --- | --- | --- |',
        '| §product_id§ | BIGINT UNSIGNED | 实物商品键 |',
        '| §book_qty§、§batch_remaining_qty§、§unmatched_qty§ | 精确整数聚合值 | 数量流水净额、未作废批次余量、未补缺口 |',
        '| §difference_qty§ | 精确整数聚合值 | 账面净额减批次余量加未补数，应为零 |', '']
    write(DIR / '06-数据字典.md', '\n'.join(result).replace('§', chr(96)))


def diagrams(tables, domains):
    for group in [None, *domains]:
        core = {n for n, t in tables.items() if not group or t['domain'] == group}
        refs, links = set(), []
        for n in tables:
            if n not in core:
                continue
            for fk in tables[n]['fk']:
                ref = fk['parent']
                refs.add(ref)
                left = '|o' if fk['optional'] else '||'
                right = 'o|' if fk['single'] else 'o{'
                line = '--' if set(fk['src']).issubset(tables[n]['pk']) else '..'
                links.append(f'    {ref} {left}{line}{right} {n} : "' + ', '.join(fk['src']) + '"')
        lines = ['erDiagram', '    %% 由 schema.mysql.sql 生成。每条关系线代表一个外键，标签为子表列。']
        for n, t in tables.items():
            if n not in core | refs:
                continue
            lines += ['    %% ' + t['title'], '    ' + n + ' {']
            for col, info in t['fields'].items():
                keys = flags(t, col)
                if 'PK' not in keys and (n not in core or not keys):
                    continue
                typ = info['type'].split('(')[0].split()[0]
                lines.append(f"        {typ} {col} " + ', '.join(keys) + ' "' + info['label'] + '"')
            lines.append('    }')
        lines.extend(links)
        filename = f'domain-{int(group):02}.mmd' if group else 'schema.mmd'
        write(FIG / filename, '\n'.join(lines) + '\n')

def export_checklist(path):
    # 07 章为唯一维护源。精致核对项附实测结果，OA 和本地项沿用原表头。
    source = read(path)
    refs = {key: f'{repo}/{file}' for key, repo, file in
            re.findall(r'^\| ([A-Z]+) \| (\S+) \| `([^`]+)` \|$', source, re.M)}
    out = StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(['编号', '来源', '分组', '核对项', '优先级', '结论', '旧接口字段或依据',
                     '新系统落点', '核对与处理', '代码依据或设计章节', '联调结果', '备注'])
    seen = set()
    for group in source.split('\n### ')[1:]:
        heading = group.splitlines()[0]
        if '| 核对项 | 优先级 |' not in group:
            continue
        origin, topic = heading.split(' · ')
        for line in group.splitlines():
            if not re.match(r'^\| [A-Z]+\d+ ', line):
                continue
            cells = [s.strip().replace('`', '') for s in line.strip('|').split('|')]
            if origin == '精致':
                result = cells.pop()
                if not result:
                    raise ValueError(f'缺少精致实测结果 {cells[0]}')
            else:
                result = '本地维护' if cells[2] == '本地维护' else '本次未调用 OA，沿用源码核对'
            item, priority, status, fields, target, action, evidence = cells
            number, label = item.split(' ', 1)
            if number in seen or status not in ('已读取', '待核实', '需补取', '无需补取', '本地维护'):
                raise ValueError(f'编号重复或结论无效 {item}')
            seen.add(number)
            evidence = re.sub(r'\b([A-Z]+) (?=\d)', lambda m: refs[m[1]] + ' ', evidence)
            writer.writerow([number, origin, topic, label, priority, status, fields, target,
                             action, evidence.replace('新 ', 'FIFO/docs/plans 章节 '), result, ''])
    if not seen:
        raise ValueError('未找到接口字段核对项')
    data = out.getvalue().encode('utf-8-sig')
    target = path.with_suffix('.csv')
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)
    print('Interface checklist:', len(seen), 'items')


def reader(tables, domains):
    from markdown_it import MarkdownIt
    md = MarkdownIt('commonmark', {'html':False}).enable('table')
    files = {'home': DIR.parents[1] / 'README.md'}
    for n in range(1, 8):
        [files[f'c{n}']] = DIR.glob(f'{n:02}-*.md')
    export_checklist(files['c7'])
    files['atlas'] = FIG / 'README.md'
    link_map = {path.resolve(): '#' + key for key, path in files.items()}
    link_map[DIR / 'index.html'] = '#home'
    ids, sections = set(), []
    for key, path in files.items():
        body = md.render(read(path))
        if '<p>|' in body or '**' in body:
            raise ValueError(f'请检查 Markdown 渲染 {path}')

        def link(m):
            kind, url = m.groups()
            target, _, mark = unquote(url).partition('#')
            p = (path.parent / target).resolve() if target else path
            if p in link_map:
                url = '#' + mark if mark else link_map[p]
            elif p.is_file() and p.is_relative_to(DIR):
                url = p.relative_to(DIR).as_posix()
            elif p == DIR.parent / '部署说明.md':
                url = '../部署说明.md'
            elif p == DIR.parents[1] / '.env.example':
                url = '../../.env.example'
            else:
                raise ValueError(f'无效或非本地链接 {path.name} {url}')
            return f'{kind}="{escape(url)}"'

        body = re.sub(r'(href|src)="([^"]+)"', link, body)
        counter = iter(range(1, 500))

        def heading(m):
            level, label = m.groups()
            target = key + '-' + str(next(counter))
            table = label.split(' · ')[-1]
            extra = ''
            if key == 'c6' and table in tables:
                target = 't-' + table
                extra = f'<a class="peek" href="#er-{table}">查看关联 ↗</a>'
            if target in ids:
                raise ValueError(target)
            ids.add(target)
            return f'<h{level} id="{target}" data-name="{escape(re.sub("<[^>]+>", "", label))}">{label}{extra}</h{level}>'

        body = re.sub(r'<h([23])>(.*?)</h\1>', heading, body)
        body = body.replace('<table>', '<div class="wide" tabindex="0"><table>').replace('</table>', '</table></div>')
        def picture(m):
            url, label = m.groups()
            with (DIR / url).open('rb') as handle:
                header = handle.read(24)
            if header[:8] != b'\x89PNG\r\n\x1a\n':
                raise ValueError(url)
            w, h = struct.unpack('>II', header[16:24])
            return (f'<a class="figure" href="{url}" target="_blank" rel="noopener">'
                    f'<img width="{w}" height="{h}" loading="lazy" src="{url}" alt="{label}"></a>')

        body = re.sub(r'<img src="(.+?)" alt="(.*?)" />', picture, body)
        if key != 'home':
            body = re.sub(r'(<h1>.*?</h1>)\s*<p><a href="#home">.*?</p>', r'\1', body, count=1)
        if key == 'home':
            body = body.split('<h2')[0].split('<p>')[0] + '''<p class="summary">五个业务入口共用一套库存。销售计入原店铺，跌价按批次分给指定店铺，历史重算保留原月报。</p>
<div class="jump"><a href="#c1">开始评审　→</a><a href="#relations">浏览表关系</a></div>
<div class="metrics"><a href="#c6"><b>''' + str(len(tables)) + '''</b>业务与系统表</a><a href="#relations"><b>''' + str(sum(len(t['fk']) for t in tables.values())) + '''</b>外键关系</a><a href="#atlas"><b>17</b>业务与架构图</a></div>
<a class="figure cover" href="diagrams/02-review-arch.html"><img src="diagrams/02-review-arch.png" alt="应用架构图"></a>
''' + '<h2' + body.split('<h2', 1)[1]
        sections.append(f'<article class="{key}" id="{key}" hidden>{body}</article>')
    if any('t-' + name not in ids for name in tables):
        raise ValueError('字典缺失表名')
    relations = {}
    for name, t in tables.items():
        relations[name] = dict(title=t['title'], group=domains[t['domain']], fk=t['fk'], pk=t['pk'])
    template = read(DIR / 'tools' / 'reader.html')
    content = template.replace('<!--CHAPTERS-->', '\n'.join(sections)).replace('/*MODEL*/{}',
              json.dumps(relations, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/'))
    anchors = set(re.findall(' id="([^"]+)"', content)) | {'er-' + n for n in tables}
    for url in re.findall(r'(?:href|src)="([^"]+)"', content.split('<script>')[0]):
        if url.startswith('#'):
            if url[1:] not in anchors:
                raise ValueError('无效定位 ' + url)
        elif not (DIR / url).is_file():
            raise ValueError('无效文件 ' + url)
    write(DIR / 'index.html', content)
    print('Offline reader:', len(sections), 'sections,', len(ids), 'headings')


if __name__ == '__main__':
    db, groups = parse_model(read(SQL))
    diagrams(db, groups)
    dictionary(db, groups)
    reader(db, groups)
    print(len(db), 'tables,', sum(len(t['fields']) for t in db.values()), 'columns,',
          sum(len(t['fk']) for t in db.values()), 'foreign keys')
