"""空库设计验证。只在本机现有镜像中执行，不接受外部 DSN。"""
from pathlib import Path
import os
import secrets
import subprocess
import time

SQL = Path(__file__).resolve().parents[1] / 'database' / 'schema.mysql.sql'
IMAGE = 'mysql:8.0.46'


def docker(*args, data='', env=None, timeout=90):
    proc = subprocess.run(['docker', *args], input=data.encode('utf-8'),
                          capture_output=True, timeout=timeout, env=env)
    out, err = (b.decode('utf-8', errors='replace').strip() for b in (proc.stdout, proc.stderr))
    if proc.returncode:
        raise RuntimeError(err[:1300])
    return out


def main():
    env = dict(os.environ, MYSQL_ROOT_PASSWORD=secrets.token_urlsafe(32))
    cid = docker('run', '-d', '--rm', '--pull=never', '--network', 'none',
                 '--tmpfs', '/var/lib/mysql:rw', '-e', 'MYSQL_ROOT_PASSWORD', IMAGE, env=env)
    try:
        def query(stmt, db=True):
            cmd = 'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -uroot -N -B --default-character-set=utf8mb4'
            return docker('exec', '-i', cid, 'sh', '-c', cmd + (' fifo_design' if db else ''), data=stmt)
        for _ in range(90):
            if docker('exec', cid, 'cat', '/proc/1/comm') == 'mysqld':
                try:
                    print('MySQL', query('SELECT VERSION();', False), flush=True)
                    break
                except RuntimeError:
                    pass
            time.sleep(1)
        else:
            raise RuntimeError('隔离实例未就绪')
        query('CREATE DATABASE fifo_design CHARACTER SET utf8mb4;', False)
        query(SQL.read_text(encoding='utf-8-sig'))
        print(query("""SELECT table_type,COUNT(*) FROM information_schema.tables
                       WHERE table_schema=DATABASE() GROUP BY table_type;
                       SELECT constraint_type,COUNT(*) FROM information_schema.table_constraints
                       WHERE table_schema=DATABASE() GROUP BY constraint_type;"""), flush=True)
        run_cases(query)
    finally:
        docker('stop', '--time', '10', cid)


def run_cases(query):
    def expect(label, sql, expected):
        result = query(sql)
        if result != expected:
            raise AssertionError((label, result, expected))
        print('PASS', label, result.replace('\t', ', '))

    def reject(label, sql, code):
        try:
            query('START TRANSACTION; ' + sql + '; ROLLBACK;')
        except RuntimeError as exc:
            if 'ERROR ' + str(code) + ' ' not in str(exc):
                raise
            print('PASS', label, code)
        else:
            raise AssertionError('未拦截 ' + label)

    # 示例仅构造各阶段应有的交易事实。分配算法、报表程序和工作进程尚未开发。
    query("""
    INSERT INTO app_user VALUES(1,'tester','测试','active','zh-CN');
    INSERT INTO business_settings VALUES(1,'2026-10-01','Asia/Shanghai',1,'2026-10-01');
    INSERT INTO store VALUES(1,1,'demo','one','甲',1),(2,1,'demo','two','乙',1);
    INSERT INTO store_currency_revision VALUES
      (1,1,1,'CNY','2026-10-01',1,'2026-10-01','c1'),
      (2,2,1,'MXN','2026-10-01',1,'2026-10-01','c2');
    INSERT INTO source_account VALUES(1,'jingzhi','demo',1);
    INSERT INTO product(id,name,status) VALUES(1,'商品一','active'),(2,'商品二','active');
    INSERT INTO sales_order(id,source_account_id,external_order_no,order_scope,store_id,
        source_version,paid_at,refund_state,stock_state)
      VALUES(1,1,'S1','sale',1,'v1','2026-11-21','none','ready'),
            (2,1,'S2','sale',1,'v2','2026-11-22','none','ready');
    INSERT INTO sales_order_revision(order_id,revision_no,source_version,content_hash,store_id,paid_at,
        refund_state,fee_state,fulfillment_state,observed_at,state,source_order_amount,goods_amount,currency_revision_id,currency,
        revenue_state,unallocated_revenue)
      SELECT id,id,source_version,SHA2(external_order_no,256),1,paid_at,'none','ok','unknown',NOW(),
        'verified',160,160,1,'CNY','ok',0 FROM sales_order;
    INSERT INTO sales_order_line(id,order_id,revision_no,source_line_key,packs,line_type,amount_state)
        VALUES(1,1,1,'L1',1,'goods','missing'),(2,2,2,'L2',1,'goods','missing');
    INSERT INTO sales_component(id,line_id,order_id,revision_no,product_id,component_role,role_source,
        units_per_pack,units,revenue_basis_units,allocated_revenue,amount_source)
        VALUES(1,1,1,1,1,'sale','source',3,3,3,160,'order_units'),
              (2,1,1,1,1,'gift','source',1,1,0,0,'gift_excluded'),
              (3,2,2,2,1,'sale','source',1,1,0,100,'source_line');
    INSERT INTO sales_fee(id,order_id,revision_no,fee_key,fee_type,amount,currency,treatment)
        VALUES(1,1,1,'fee','demo',0,'CNY','included');
    UPDATE sales_order SET applied_revision_no=1,stock_revision_no=1,stock_state='posted' WHERE id=1;
    INSERT INTO inventory_batch(id,product_id,batch_no,receipt_type,received_at,created_at,quantity,
        remaining_qty,purchase_price,unit_cost,currency)
        VALUES(1,1,'B1','purchase','2026-11-11',NOW(),2,0,30,30,'CNY'),
              (2,1,'B2','purchase','2026-11-21',NOW(),1,0,40,40,'CNY');
    INSERT INTO fifo_revision VALUES(1,1,'S1','2026-11-21',0,'published',NOW()),
                                    (1,2,'B3','2026-12-02',1,'published',NOW());
    INSERT INTO stock_movement(product_id,qty_delta,source_type,source_line_id,action,posting_key,
        effective_at,recorded_at,actor_type,actor_id,request_id) VALUES
        (1,2,'batch',1,'receipt','B1','2026-11-11',NOW(),'user','1','a'),
        (1,1,'batch',2,'receipt','B2','2026-11-21',NOW(),'user','1','b'),
        (1,-3,'component',1,'sale','S1-1','2026-11-21',NOW(),'job','1','c'),
        (1,-1,'component',2,'sale','S1-2','2026-11-21',NOW(),'job','1','c');
    INSERT INTO stock_shortage(id,component_id,product_id,valid_from_rev,initial_qty,paid_at,created_at,
        estimate_batch_id,estimate_unit_cost,estimate_currency,estimate_source,estimated_at)
        VALUES(1,2,1,1,1,'2026-11-21',NOW(),2,40,'CNY','last_receipt',NOW());
    INSERT INTO sale_cost_detail(id,component_id,product_id,batch_id,quantity,unit_cost,issued_at,issue_seq,
        matched_at,posting_key,valid_from_rev,cost_amount)
        VALUES(1,1,1,1,2,30,'2026-11-21',1,NOW(),'S1-1',1,60),(2,1,1,2,1,40,'2026-11-21',2,NOW(),'S1-1',1,40);
    INSERT INTO product_rule VALUES(1,1,'2026-10-01',1,'stable',0,1,'demo',NOW());
    INSERT INTO provision_policy(id,effective_on,revision,operator_id,reason,recorded_at)
        VALUES(1,'2026-10-01',1,1,'demo',NOW());
    INSERT INTO batch_allocation VALUES(1,1,1,'from_arrival','2026-11-11',NOW(),1,'demo');
    INSERT INTO batch_allocation_store VALUES(1,1),(1,2);
    """)
    query('\n'.join(f"""
    INSERT INTO provision_movement(id,batch_id,product_id,business_date,movement_type,amount,source_key,
          calc_revision,policy_revision,rule_revision)
        VALUES({n},1,1,'2026-11-{n+11}','accrual',0.60,'daily',1,1,1);
    INSERT INTO provision_share(movement_id,allocation_id,batch_id,store_id,amount)
        VALUES({n},1,1,1,0.30),({n},1,1,2,0.30);""" for n in range(1, 11)))
    query("""
    INSERT INTO provision_movement(id,batch_id,product_id,business_date,movement_type,amount,source_key,
          calc_revision,policy_revision,rule_revision)
        VALUES(11,1,1,'2026-11-21','sale_writeoff',-6,'S1',1,1,1);
    INSERT INTO provision_share(movement_id,allocation_id,batch_id,store_id,amount)
        VALUES(11,1,1,1,-3),(11,1,1,2,-3);
    """)
    balance = 'SELECT book_qty,batch_remaining_qty,unmatched_qty,difference_qty FROM stock_balance WHERE product_id=1'
    profits = """
    WITH total AS (
      SELECT (SELECT SUM(allocated_revenue) FROM sales_component WHERE order_id=1) AS revenue,
             (SELECT SUM(cost_amount) FROM sale_cost_detail WHERE valid_to_rev IS NULL)
              + (SELECT SUM(o.unmatched_qty*s.estimate_unit_cost) FROM open_shortage o
                 JOIN stock_shortage s ON s.id=o.shortage_id) AS cogs
    ), shares AS (
      SELECT store_id,SUM(s.amount) expense FROM provision_share s JOIN provision_movement m ON m.id=s.movement_id
       WHERE movement_type='accrual' AND m.valid_to_rev IS NULL GROUP BY store_id
    )
    SELECT cogs,revenue-cogs,revenue-cogs-a.expense,-b.expense,revenue-cogs-a.expense-b.expense
    FROM total CROSS JOIN shares a CROSS JOIN shares b WHERE a.store_id=1 AND b.store_id=2
    """
    expect('负库存与独立缺口', balance, '-1\t0\t1\t0')
    expect('补前成本、毛利、甲、乙、合计', profits, '140.000000\t20.000000\t17.000000\t-3.000000\t14.000000')
    expect('实物件数与收入分母', 'SELECT SUM(units),SUM(revenue_basis_units) FROM sales_component WHERE order_id=1', '4\t3')
    query("""INSERT INTO stock_count VALUES(1,1,'2026-11-22',1,0,-1,0,1,1,'C1',1)""")
    expect('盘点不冲缺口', 'SELECT actual_qty-batch_remaining_qty FROM stock_count', '0')
    reject('跨单选择财务版本','UPDATE sales_order SET applied_revision_no=2 WHERE id=1',1452)
    reject('跨订单版本费用','INSERT INTO sales_fee_allocation VALUES(1,3,1,1,1,\'direct\')',1452)
    reject('相同过账键重复扣量',"UPDATE stock_movement SET posting_key='S1-1' WHERE posting_key='S1-2'",1062)
    reject('赠品参与收入','UPDATE sales_component SET allocated_revenue=1 WHERE id=2',3819)
    reject('负批次余量','UPDATE inventory_batch SET remaining_qty=-1 WHERE id=1',3819)
    reject('跨商品引用批次','UPDATE inventory_batch SET product_id=2 WHERE id=1',1451)
    reject('同一商品重复有效缺口',"""INSERT INTO stock_shortage(component_id,product_id,valid_from_rev,
       initial_qty,paid_at,created_at,estimate_source) VALUES(2,1,2,1,NOW(),NOW(),'unavailable')""",1062)
    reject('重复分配承担店铺','INSERT INTO batch_allocation_store VALUES(1,1)',1062)
    reject('不完整手工暂估',"""UPDATE stock_shortage SET estimate_source='manual',estimate_batch_id=NULL""",3819)
    # 取消后冲销，以便同一笔缺口继续验证采购补齐。
    query("""
    INSERT INTO app_user VALUES(2,'reviewer','复核','active','zh-CN');
    INSERT INTO warehouse_policy VALUES
      (1,'unshipped_cancel',1,'direct','2026-10-01',1,'init',NOW()),
      (2,'reversal',1,'dual','2026-10-01',1,'init',NOW()),
      (3,'manual_out',1,'dual','2026-10-01',1,'init',NOW()),
      (4,'return',1,'direct','2026-10-01',1,'init',NOW());
    INSERT INTO inventory_adjustment(id,product_id,kind,request_key,source_action_key,confirmed_at,
        effective_at,recorded_at,actor_id,reason,policy_id,approval_mode,confirmed_by)
       VALUES(1,1,'unshipped_cancel','cancel','e1','2026-12-01','2026-12-01',NOW(),1,'demo',1,'direct',1);
    INSERT INTO cancel_source(adjustment_id,component_id,product_id,shortage_id,quantity,cost_state,
       cost_amount,currency,evidence_ref,valid_from_rev,unit_cost,cost_revision)
       VALUES(1,2,1,1,1,'estimated',40,'CNY','e1',1,40,1);
    INSERT INTO stock_movement(product_id,qty_delta,source_type,source_line_id,action,posting_key,
        effective_at,recorded_at,actor_type,actor_id,request_id)
       VALUES(1,1,'cancel',1,'cancel','C2','2026-12-01',NOW(),'user','1','d');
    """)
    expect('取消先冲缺口',balance,'0\t0\t0\t0')
    reject('取消缺少来源','UPDATE cancel_source SET shortage_id=NULL',3819)
    query("""
    INSERT INTO inventory_adjustment(id,product_id,kind,original_adjustment_id,request_key,confirmed_at,
        effective_at,recorded_at,actor_id,reason,policy_id,approval_mode,confirmed_by)
        VALUES(2,1,'reversal',1,'reverse','2026-12-01','2026-12-01',NOW(),1,'demo',2,'dual',2);
    INSERT INTO stock_movement(product_id,qty_delta,source_type,source_line_id,action,posting_key,
        effective_at,recorded_at,actor_type,actor_id,request_id,reverses_id)
        SELECT 1,-1,'adjustment',2,'reversal','C3','2026-12-01',NOW(),'user','1','e',id
        FROM stock_movement WHERE posting_key='C2';
    """)
    expect('冲销取消恢复缺口',balance,'-1\t0\t1\t0')
    query("""
    INSERT INTO inventory_batch(id,product_id,batch_no,receipt_type,received_at,created_at,quantity,
        remaining_qty,purchase_price,unit_cost,currency)
        VALUES(3,1,'B3','purchase','2026-12-02',NOW(),1,0,50,50,'CNY');
    INSERT INTO stock_movement(product_id,qty_delta,source_type,source_line_id,action,posting_key,
        effective_at,recorded_at,actor_type,actor_id,request_id)
       VALUES(1,1,'batch',3,'receipt','B3','2026-12-02',NOW(),'user','1','f');
    INSERT INTO sale_cost_detail(component_id,product_id,batch_id,quantity,unit_cost,issued_at,issue_seq,
        matched_at,shortage_id,posting_key,valid_from_rev,cost_amount)
        VALUES(2,1,3,1,50,'2026-11-21',3,'2026-12-02',1,'S1-2',2,50);
    """)
    expect('补缺后当前数量',balance,'0\t0\t0\t0')
    expect('补货不改十一月结存',"""SELECT SUM(qty_delta) FROM stock_movement WHERE effective_at<'2026-12-01'""",'-1')
    expect('补后成本、毛利、甲、乙、合计',profits,'150.000000\t10.000000\t7.000000\t-3.000000\t4.000000')
    query("""
    INSERT INTO report_period VALUES(1,1,'2026-11-01',NULL,3),(2,1,'2026-12-01',NULL,0);
    INSERT INTO report_revision(id,period_id,version_no,job_key,data_revision,reason_code,source_ref,policy_version,
        result_hash,quality_state,created_at)
      VALUES(1,1,1,'j1',1,'first','demo','v1',SHA2('A',256),'estimate',NOW()),
            (2,1,2,'j2',2,'cost','demo','v1',SHA2('B',256),'ready',NOW()),
            (3,1,3,'j3',3,'change','demo','v1',SHA2('A',256),'estimate',NOW());
    INSERT INTO report_confirmation VALUES(1,1,NOW(),'confirm');
    UPDATE report_period SET current_version_no=3 WHERE id=1;
    INSERT INTO store_expense_input(store_id,expense_month,category,currency,amount,action,revision,request_key,
        reason,operator_id,recorded_at)
      VALUES(1,'2026-11-01','office','CNY',0,'override',1,'i1','demo',1,NOW()),
            (1,'2026-11-01','office','CNY',NULL,'clear',2,'i2','demo',1,NOW());
    """)
    expect('月报 A-B-A 和最初确认版',"""SELECT COUNT(*),COUNT(DISTINCT result_hash),MAX(c.revision_id)
        FROM report_revision v LEFT JOIN report_confirmation c ON c.revision_id=v.id""",'3\t2\t1')
    expect('费用零值与清空',"""SELECT COUNT(amount),COUNT(*) FROM store_expense_input""",'1\t2')
    reject('跨月指向版本','UPDATE report_period SET current_version_no=1 WHERE id=2',1452)
    reject('重复发布任务',"UPDATE report_revision SET job_key='j2' WHERE id=3",1062)
    reject('清空仍带金额',"UPDATE store_expense_input SET amount=0 WHERE action='clear'",3819)
    reject('零汇率',"""INSERT INTO store_fx_revision(store_id,period_id,currency,revision,mode,rate_to_cny,
        operator_id,recorded_at,request_key) VALUES(1,1,'USD',1,'manual',0,1,NOW(),'fx')""",3819)
    reject('快照跨店铺',"""INSERT INTO report_snapshot VALUES(1,1,'store/2',1,'profit',1,JSON_OBJECT())""",3819)

    # 兼容预留的部分行已知算例。退款归月由财务填写的日期决定，库存不随之变动。
    query("""
    UPDATE sales_order_line SET source_line_amount=100,amount_state='known' WHERE id=2;
    INSERT INTO sales_order_line(id,order_id,revision_no,source_line_key,packs,line_type,amount_state)
      VALUES(3,2,2,'L3',1,'goods','missing'),(4,2,2,'L4',1,'goods','missing');
    INSERT INTO sales_component(id,line_id,order_id,revision_no,product_id,component_role,role_source,
        units_per_pack,units,revenue_basis_units,allocated_revenue,amount_source)
      VALUES(4,3,2,2,2,'sale','source',2,2,2,40,'remaining_units'),
            (5,4,2,2,1,'sale','source',1,1,1,20,'remaining_units'),
            (6,4,2,2,1,'gift','source',1,1,0,0,'gift_excluded');
    UPDATE sales_order SET applied_revision_no=2,refund_state='flagged',refund_review_state='pending' WHERE id=2;
    """)
    expect('仅有退款标记没有财务金额',"""SELECT o.refund_review_state, COUNT(r.id)
        FROM sales_order o LEFT JOIN sales_refund r ON o.id=r.order_id
        WHERE o.id=2 GROUP BY o.refund_review_state""", 'pending\t0')
    query("""
    INSERT INTO sales_refund VALUES(1,2,'R1',NULL);
    INSERT INTO sales_refund_revision(refund_id,order_id,revision_no,source_version,order_revision_no,
        refunded_on,received_at,amount,currency,allocation_basis,total_units,unallocated_amount,state,
        confirmed_by,confirmed_at,request_key)
      VALUES(1,2,1,'v2',2,'2026-12-12','2027-01-02',40,'CNY','actual_units',4,0,'confirmed',
             2,'2027-02-03','confirm-1');
    INSERT INTO refund_allocation(refund_id,revision_no,order_id,order_revision_no,component_id,basis_units,amount)
      SELECT 1,1,2,2,id,units,40*units/4 FROM sales_component WHERE order_id=2 AND component_role='sale';
    UPDATE sales_refund SET applied_revision_no=1 WHERE id=1;
    UPDATE sales_order SET refund_review_state='confirmed' WHERE id=2;
    """)
    expect('保留已知实收并按剩余三件均摊',"""SELECT SUM(allocated_revenue),SUM(revenue_basis_units),
      SUM(IF(amount_source='remaining_units',allocated_revenue,0)) FROM sales_component
      WHERE order_id=2""", '160.000000\t3\t60.000000')
    expect('整单退款按四件正价实物均摊',"""SELECT SUM(basis_units),SUM(amount),
      SUM(IF(component_id=3,amount,0)) FROM refund_allocation""",'4\t40.000000\t10.000000')
    expect('付款和退款分别归月',"""SELECT DATE_FORMAT(o.paid_at,'%Y-%m'),DATE_FORMAT(r.refunded_on,'%Y-%m')
      FROM sales_refund_revision r JOIN sales_order o ON o.id=r.order_id""",'2026-11\t2026-12')
    expect('单独记录退款不新增库存流水','SELECT COUNT(*) FROM stock_movement','7')
    reject('赠品不能接受退款分摊',"""UPDATE refund_allocation SET component_id=6 WHERE component_id=3""",1452)
    reject('已知行不重复参与余额分配',"""UPDATE sales_component SET revenue_basis_units=1 WHERE id=3""",3819)

    # 以下数据只验证设计约束与核对公式，不模拟 API、身份认证或工作进程。
    query("""
    INSERT INTO sales_order_revision(order_id,revision_no,source_version,base_revision_no,content_hash,
        store_id,paid_at,refund_state,fee_state,fulfillment_state,observed_at,state,time_change_mode,revenue_state)
        VALUES (1,2,'v2',1,SHA2('v2',256),1,'2026-12-01','none','ok','unknown',NOW(),
                'pending_finance','cross_month','ok');
    """)
    expect('跨月候选保留原指针','SELECT applied_revision_no,stock_revision_no FROM sales_order WHERE id=1','1\t1')
    reject('跨月更正无财务确认人',"""UPDATE sales_order_revision SET state='approved'
        WHERE order_id=1 AND revision_no=2""",3819)
    query("""UPDATE sales_order_revision SET state='approved',reviewed_by=2,reviewed_at=NOW()
        WHERE order_id=1 AND revision_no=2""")
    expect('跨月更正复核留痕',"""SELECT reviewed_by FROM sales_order_revision
        WHERE order_id=1 AND revision_no=2 AND state='approved'""",'2')
    expect('下调上限不冲回原准备',"""SELECT 80+GREATEST(0,LEAST(1,70-80))""",'80')
    expect('混合单三件正价实物均分整单实收',"""SELECT CAST(150/3 AS DECIMAL(10,2))""",'50.00')

    reject('双人冲销不能自己确认',"""UPDATE inventory_adjustment SET confirmed_by=actor_id WHERE id=2""",3819)
    reject('不可绕过审批模式',"""UPDATE inventory_adjustment SET approval_mode='direct' WHERE id=2""",1452)
    reject('禁止把冲销改成自动审批',"""UPDATE warehouse_policy SET approval_mode='automatic' WHERE id=3""",3819)
    query("""
    INSERT INTO inventory_adjustment(id,product_id,kind,request_key,effective_at,recorded_at,actor_id,reason,
        policy_id,approval_mode) VALUES(3,1,'manual_out','a3',NOW(),NOW(),1,'demo',3,'dual');
    """)
    reject('手工调整禁止自审',"""UPDATE inventory_adjustment SET confirmed_at=NOW(),confirmed_by=1 WHERE id=3""",3819)
    query("UPDATE inventory_adjustment SET confirmed_at=NOW(),confirmed_by=2 WHERE id=3")
    expect('双人审核保留不同身份','SELECT actor_id,confirmed_by FROM inventory_adjustment WHERE id=3','1\t2')
    reject('纯冲缺口不能恢复实物准备',"""INSERT INTO provision_movement(batch_id,product_id,business_date,
       movement_type,amount,source_key,calc_revision,policy_revision,rule_revision,cancel_source_id)
       VALUES(1,1,'2026-12-01','cancel_restore',3,'invalid',2,1,1,1)""",1452)

    query("""
    INSERT INTO inventory_adjustment(id,product_id,kind,request_key,confirmed_at,effective_at,recorded_at,
        actor_id,reason,policy_id,approval_mode,confirmed_by,source_action_key)
        VALUES(4,1,'return','r4','2026-12-05','2026-12-05',NOW(),1,'demo',4,'direct',1,'ref4'),
              (5,1,'unshipped_cancel','c5','2026-12-02','2026-12-02',NOW(),1,'demo',1,'direct',1,'ref5');
    INSERT INTO inventory_batch(id,product_id,batch_no,receipt_type,received_at,created_at,quantity,
        remaining_qty,unit_cost,currency,prior_stock_days)
        VALUES(4,1,'B4','return','2026-12-05',NOW(),1,1,30,'CNY',10);
    INSERT INTO inventory_adjustment_line(id,adjustment_id,product_id,batch_id,qty_delta,unit_cost,currency,provision_delta)
        VALUES(1,4,1,4,1,30,'CNY',3),(2,5,1,1,1,30,'CNY',6.30);
    INSERT INTO provision_movement(id,batch_id,product_id,business_date,movement_type,amount,source_key,
          calc_revision,policy_revision,rule_revision)
        VALUES(12,4,1,'2026-12-05','return_restore',3,'r4',2,NULL,NULL);
    INSERT INTO return_source(adjustment_line_id,product_id,batch_id,component_id,quantity,unit_cost,
        reversed_cost,restored_provision,currency,match_method,preview_version,owner_choice,
        restore_movement_id,manual_ref,manual_note)
        VALUES(1,1,4,1,1,30,30,3,'CNY','manual_history',1,'pending',12,'receipt-1','warehouse proof');
    """)
    expect('无出库组手动补齐成本库龄及跌价',"""SELECT r.unit_cost,b.prior_stock_days,r.restored_provision
      FROM return_source r JOIN inventory_batch b ON b.id=r.batch_id WHERE r.issue_part_id IS NULL""",
      '30.000000\t10\t3.000000')
    reject('新增跌价仍须关联参数版本',"""INSERT INTO provision_movement(batch_id,product_id,business_date,
      movement_type,amount,source_key,calc_revision,policy_revision,rule_revision)
      VALUES(4,1,'2026-12-05','accrual',3,'new-r4',2,NULL,NULL)""",3819)
    reject('补录缺凭证依据',"UPDATE return_source SET manual_note=' '",3819)
    reject('凭证行不能重复回库',"""INSERT INTO return_source(adjustment_line_id,product_id,batch_id,component_id,
      quantity,unit_cost,reversed_cost,restored_provision,currency,match_method,preview_version,owner_choice,
      restore_movement_id,manual_ref,manual_note)
      VALUES(1,1,4,1,1,30,30,3,'CNY','manual_history',1,'pending',12,'receipt-1','warehouse proof')""",1062)

    # 11 月 21 日扣库，12 月 2 日恢复一件。原计提 3 元，11 个待发日每天 0.30 元。
    query("""
    INSERT INTO issue_part(id,cost_detail_id,component_id,product_id,batch_id,part_no,quantity,prior_stock_days,
       writeoff_amount,movement_id) VALUES(1,1,1,1,1,1,2,10,6,11);
    INSERT INTO cancel_source(id,adjustment_id,component_id,product_id,issue_part_id,batch_id,adjustment_line_id,
       quantity,cost_state,cost_amount,currency,evidence_ref,valid_from_rev,unit_cost,cost_revision)
       VALUES(2,5,1,1,1,1,2,1,'actual',30,'CNY','ref5',2,30,1);
    INSERT INTO provision_movement(batch_id,product_id,business_date,movement_type,amount,source_key,
       calc_revision,policy_revision,rule_revision,cancel_source_id)
       VALUES(1,1,'2026-12-02','cancel_restore',3,'restore5',2,1,1,2);
    INSERT INTO provision_movement(batch_id,product_id,business_date,movement_type,amount,source_key,
       calc_revision,policy_revision,rule_revision,cancel_source_id,basis_date)
       WITH RECURSIVE days_waiting AS (
           SELECT DATE('2026-11-22') AS d UNION ALL
           SELECT d+INTERVAL 1 DAY FROM days_waiting WHERE d<'2026-12-02'
       ) SELECT 1,1,'2026-12-02','accrual',0.30,CONCAT('c5-',d),2,1,1,2,d FROM days_waiting;
    """)
    expect('确认月仅扣补提额',"""SELECT COUNT(basis_date),SUM(amount),SUM(IF(movement_type='accrual',amount,0))
       FROM provision_movement WHERE cancel_source_id=2 AND MONTH(business_date)=12""",
       '11\t6.300000\t3.300000')
    reject('同一日重复补提',"""INSERT INTO provision_movement(batch_id,product_id,business_date,movement_type,
       amount,source_key,calc_revision,policy_revision,rule_revision,cancel_source_id,basis_date)
       VALUES(1,1,'2026-12-02','accrual',0.30,'repeat',2,1,1,2,'2026-12-02')""",1062)
    reject('补提日期晚于确认日',"""UPDATE provision_movement SET basis_date='2026-12-03'
       WHERE cancel_source_id=2 AND basis_date='2026-12-01'""",3819)
    query("""
    INSERT INTO oa_expense_pull(id,corp_id,expense_month,revision,payload_hash,status,fetched_at)
        VALUES(1,'demo','2026-11-01',1,SHA2('oa',256),'published',NOW());
    INSERT INTO oa_expense_row VALUES(1,1,'office','all',NULL,6000,'CNY',1);
    INSERT INTO oa_expense_share VALUES(1,1,NULL,'office_auto',3000),(1,2,NULL,'office_auto',3000);
    INSERT INTO store VALUES(3,1,'demo','new','新店',1);
    """)
    expect('新增店铺不改变已保存的场地分摊',"""SELECT COUNT(*),SUM(amount) FROM oa_expense_share
       WHERE row_id=1""",'2\t6000.000000')

    # 交易币种取付款日适用版本。这里只验证结构及核对 SQL，不替代 API 鉴权或并发测试。
    query("""INSERT INTO store_currency_revision VALUES
        (3,1,2,'MXN','2026-12-01',1,'2026-11-29','c3');""")
    expect('迟到订单按付款日匹配店铺币种',"""SELECT currency FROM store_currency_revision
        WHERE store_id=1 AND effective_from<='2026-11-22'
        ORDER BY effective_from DESC,revision DESC LIMIT 1""",'CNY')
    expect('生效日切换新币种',"""SELECT currency FROM store_currency_revision
        WHERE store_id=1 AND effective_from<='2026-12-01'
        ORDER BY effective_from DESC,revision DESC LIMIT 1""",'MXN')
    expect('改币后退款沿用原币并分开三种日期',"""SELECT o.currency,r.currency,r.refunded_on,
        DATE(r.received_at),DATE(r.confirmed_at),r.confirmed_by
        FROM sales_refund_revision r JOIN sales_order_revision o
        ON (r.order_id,r.order_revision_no)=(o.order_id,o.revision_no)
        WHERE refund_id=1""",'CNY\tCNY\t2026-12-12\t2027-01-02\t2027-02-03\t2')
    reject('币种不能小写',"""INSERT INTO store_currency_revision
        VALUES(4,2,2,'usd','2026-12-01',1,NOW(),'bad')""",3819)
    reject('重复提交店铺币种',"""INSERT INTO store_currency_revision
        VALUES(4,1,3,'USD','2027-01-01',1,NOW(),'c3')""",1062)
    reject('拒绝跨店币种版本',"""UPDATE sales_order_revision SET currency_revision_id=2,currency='MXN'
        WHERE order_id=1 AND revision_no=1""",1452)
    reject('拒绝订单金额无币种版本',"""UPDATE sales_order_revision SET currency_revision_id=NULL
        WHERE order_id=1 AND revision_no=1""",3819)
    reject('退款不得切换为店铺新币种',"""UPDATE sales_refund_revision SET currency='MXN' WHERE refund_id=1""",1452)
    reject('退款金额须为正数',"""UPDATE sales_refund_revision SET amount=0 WHERE refund_id=1""",3819)
    reject('退款不能缺少实际日期',"""UPDATE sales_refund_revision SET refunded_on=NULL WHERE refund_id=1""",1048)
    reject('退款不得引用不存在的财务用户',"""UPDATE sales_refund_revision SET confirmed_by=999 WHERE refund_id=1""",1452)
    reject('同单本地退款号不能重复',"""INSERT INTO sales_refund VALUES(2,2,'R1',NULL)""",1062)
    query("""INSERT INTO sales_refund VALUES(2,2,'R2',NULL);""")
    second = """INSERT INTO sales_refund_revision(refund_id,order_id,revision_no,source_version,
        order_revision_no,refunded_on,received_at,amount,currency,allocation_basis,total_units,
        unallocated_amount,state,confirmed_by,confirmed_at,request_key)
        VALUES(2,2,1,'v2',2,'2026-12-12','2027-01-02',40,'CNY','pending',NULL,40,
               'confirmed',2,'2027-02-03','confirm-1')"""
    reject('同单相同财务请求不能重复入账',second,1062)
    query(second.replace('confirm-1','confirm-2')+'; UPDATE sales_refund SET applied_revision_no=1 WHERE id=2;')
    expect('同单同日同额两笔独立退款',"""SELECT COUNT(*),SUM(v.amount)
        FROM sales_refund r JOIN sales_refund_revision v ON (r.id,r.applied_revision_no)=(v.refund_id,v.revision_no)
        WHERE r.order_id=2 AND v.state='confirmed'""",'2\t80.000000')
    expect('财务追加确认后库存流水不变','SELECT COUNT(*) FROM stock_movement','7')


if __name__ == '__main__':
    main()
