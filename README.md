# 轻量进销存系统

**本地联调**　FIFO 通过精致商家端同步商品和订单，管理员可复用商家账号并按店铺分配用户。各店共用实物库存，已打包订单按精致发货时间扣库。库存页分开显示全仓余量和授权店铺的退款件数。实物退回由仓库按实收数量入库。原财务流程保留。

[打开离线阅读页](./docs/plans/index.html) · [按表查看关联](./docs/plans/index.html#relations) · [建表 SQL](./docs/plans/database/schema.mysql.sql)

首发交付见 [Linux 部署说明](./docs/部署说明.md) 和 [环境配置样例](./.env.example)。

## 运行脱敏验收

安装 Python 3.12 和 uv，启动 Docker 并准备本机的 `mysql:8.0.46` 镜像。在项目根目录执行以下命令。

```powershell
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
```

测试在独立的临时 MySQL 中从空库应用 Alembic 迁移，生成样例商品、店铺、币种与 SKU 映射，再通过本机 HTTP 调用 FastAPI。验收结束时释放临时 MySQL。跨批次样例使用两批同一商品，先扣 3 件 × 13 元，再扣 2 件 × 21 元，订单成本为 81 元，批次剩余 3 件。并发重试场景向同一来源订单提交 6 次，验证只过账 1 次。

## 启动本地 API

为项目准备独立的 MySQL 库。在环境中设置 `FIFO_DATABASE_URL`（SQLAlchemy 的 `mysql+pymysql` 连接串）、随机的 `FIFO_API_TOKEN`（至少 32 个 ASCII 字符）和 `FIFO_ACTOR_LOGIN`（默认 `fifo-dev`），再执行迁移和启动。

```powershell
uv run --locked alembic upgrade head
uv run --locked uvicorn fifo_app.main:app --host 127.0.0.1
```

应用接口文档在本机的 `/docs`。种子主数据的完整例子见 `tests/test_fifo_api.py`。发送业务请求前需要启用设置、有效操作人，以及关联的商品和店铺资料。订单还需要有效的来源账号与销售 SKU 映射。开发接口使用 Bearer 凭据和本地活动用户留痕。

## 初始化首批店铺、商品和精致 SKU

迁移完成后，将已核对的主数据保存为 UTF-8 JSON。店铺的 `platform` 和 `shop_uid` 分别来自精致订单单头 `shopSource` 和订单明细 `shopUid`。`sales_sku` 使用明细 `skuCode`。每份对应的实物件数及赠品按商品资料核实后填写。

```json
{
  "business_start_at": "2026-12-01T00:00:00+08:00",
  "business_timezone": "Asia/Shanghai",
  "jingzhi_account": "default",
  "stores": [{"platform": "demo", "shop_uid": "demo-shop", "name": "样例店铺", "currency": "CNY", "currency_from": "2026-12-01"}],
  "products": [{"sku": "LOCAL-A", "name": "样例实物商品", "jingzhi_identity": {"productCode": "CATALOG-A", "id": "12345", "productUid": "67890"}}],
  "sku_rules": [{"platform": "demo", "shop_uid": "demo-shop", "sales_sku": "JZ-A", "components": [{"product_sku": "LOCAL-A", "role": "sale", "units_per_pack": 1}]}]
}
```

先校验文件，再用 `FIFO_DATABASE_URL` 指定已迁移的目标库。`FIFO_ACTOR_LOGIN` 指定初始化操作人，空账套首次应用时会建立该账号记录。应用命令中的库名必须与目标连接一致。

```powershell
uv run --locked python -m fifo_app.bootstrap_catalog --file .\first-catalog.json
uv run --locked python -m fifo_app.bootstrap_catalog --file .\first-catalog.json --apply --database fifo_new
```

同一份文件重跑会复用已经匹配的记录。任一店铺、商品、币种或 SKU 拆分与现有内容冲突时，整批回滚。应用时登记文件指纹、精致账号、原始标识及实际商品 ID。可选的 `jingzhi_identity` 应取自首批已经核实的精致原始记录。填写商品编码和保存的 ID 或 UID，两者都有时一起填写。缺少原始标识的商品可继续导入基础资料，由人工核实或完整规格匹配处理目录关联。

## 浏览器工作台

API 启动后打开同一地址下的 `/app/`，输入登录账号和密码。工作台使用同源会话，左下角账号菜单可退出登录。服务凭据仅供后台集成使用。默认打开库存信息，无库存权限时进入有权访问的页面。销售和报表的店铺筛选在各自页面内，商品和库存保持全店共享。

| 页面 | 当前可用功能 |
| --- | --- |
| 商品信息 | 查询共享实物和精致目录，维护商品关联、内部 SKU 和各店销售 SKU |
| 库存信息 | 查看全仓当前库存和授权店铺退款数量，录入期初、补录单价，办理入库、退货、调整和盘点 |
| 销售信息 | 在「全部订单」「退款订单」中筛选授权店铺的订单，在原行下方展开商品、发货和退款明细 |
| 系统设置 | 查询店铺和回库策略，管理用户及权限，配置仓库审批与跌价参数，查看操作日志 |
| 报表 | 查看单店本月、上月及累计损益、授权店铺横向比较、商品跨期毛利和批次／SKU 跌价。按授权生成旧版格式的财务附件，也可独立确认、对比和导出损益月报 |

库存结存的合计按所有匹配商品计算，退款数量只统计获授权店铺。可在「入库批次」查看费用单及分摊明细。具备相应权限的管理员可在页头展开「最近记账」。

从旧库保留用户和权限重新启用时，先按[部署说明](./docs/部署说明.md)准备空账套。用「库存信息 → 更多操作（•••）→ 期初库存」手工填写或导入 Excel，预览后按内部 SKU 确认共享实盘件数。管理员核对实盘后在同一菜单点「完成期初录入」。未录入商品按零期初处理，后续新品正常出库。单位成本可空，完成后仍可补价。原地升级的账套没有期初录入入口。[期初与跨期规则](./docs/plans/03-销售与库存.md)

首次初始化时，先建立账套和一个已有的启用用户，再在项目目录运行 `uv run --locked python -m fifo_app.bootstrap_access <登录名>`。命令会交互式设置密码、登记当前已实现的权限，并授予该用户权限管理和日志查询权限。业务权限通过角色单独授予。原有 Bearer 凭据继续供开发和集成使用。

给已有网页登录的 `fifo-admin` 显式授予首位超级管理员时，运行 `uv run --locked python -m fifo_app.bootstrap_access --grant-super-admin fifo-admin`。超级管理员的系统权限在账号会话中生效。普通权限管理员在超级管理员开通后按其岗位权限和店铺范围维护授权。部署顺序见 [Linux 部署说明](./docs/部署说明.md)。

`settings.manage_access` 管理用户与角色，`settings.read` 提供只读配置查询，`audit.read` 查询日志。单个角色可按用户授权至指定店铺或全部店铺。全局权限在该角色授权为全部店铺时生效。浏览器账号的订单列表与详情校验 `sales.orders.read`，共享库存校验 `inventory.read`，采购入库另需 `inventory.receipt.post`。实现与接口见[商品同步与系统权限](./docs/plans/02-商品同步与权限.md)。

在「商品信息 → 精致目录」选择待关联条目，点「关联实物商品」，按名称或内部 SKU 选已有商品，或填写商品名称和内部 SKU 新建。可从精致目录或实物商品页进入「设置销售 SKU」，按店铺填写精致订单明细的 `skuCode` 和每份扣减件数。在「销售信息」可查看待处理订单的精致销售 SKU、购买份数和待处理原因。目录关联与新建需要全局 `catalog.link.manage`，销售 SKU 需对应店铺的 `sales.sku_rule.manage`。

在「库存信息 → 采购入库」可切换为从精致目录选商品。已有实物档案时直接使用。未关联时，可选择原实物商品，或确认是新品并当场建档。档案、关联和入库在同一事务保存。已核实同一款同一规格的精致新旧编码可指向同一实物档案，使用原内部 SKU 和批次。

商家订单优先用店铺的销售 SKU 规则匹配实物和装量。缺少直接规则时，按同一商家账号下已核实的唯一简单别名核对销售编码。商品或装量待核对的订单留在待处理，补齐规则后同步任务复查原单。

首批资料应用时登记文件指纹及已核实的商品来源标识，供目录关联时核对。「精致目录」和采购入库的精致选品仅列出启用账号下有效的商家 SKU。同步发现同一来源记录的映射编码变化时，标记冲突并保留原关联供核对。

剩余条目可在「精致目录 → 自动关联预览 → 录入核实依据」粘贴 Excel 表格或 CSV。按表头填写当前内部 SKU、名称及从旧系统或首批资料核实的依据。选择同名匹配时须核实型号、颜色和材质三项。补齐时在同一行带上已核实字段，出现矛盾时页面会指出冲突行。有原始来源记录时可填写精致账号、商品编码、ID 或 UID，同一账号内须能唯一定位目录条目。

预览显示可关联、待确认和冲突项目。确认后，系统批量保存有直接来源依据的关联，或名称完全一致、只有一个启用候选且规格逐项一致的关联。精致条目或核实依据发生变化时，请刷新预览再确认。已关联条目出现来源或规格冲突时，可从预览点「复核关联」，填写依据后保留当前关联或改选启用商品。每次复核保留原关联版本。订单扣库按店铺销售 SKU 和每份件数计算。

首次映射从账套启用时生效。修改单品规则前点「查看现有映射」。尚未被订单引用的规则更正沿用原生效时间，已被引用的规则更正从保存时起生成新版本，后续按实际付款时点匹配。保存相同配置会返回已有规则。

在「库存信息 → 盘点记录」按批次录入实际可售数量，原销售缺口单列。盘点有差额时自动生成调整单。「调整与复核」办理手工调增调减，并受理盘点差额。三种操作默认由另一名获授权的人员复核，仓库管理员可以在「系统设置 → 仓库审批」配置新单的入账方式。旧单保留提交时的策略。已入账单重复确认时返回原结果。 [盘点与调整实现](./docs/plans/03-销售与库存.md)

补同步的商家订单按发货时间重排 FIFO，原工厂订单沿用付款时间。「库存信息 → 盘点核对」显示受影响的盘点和处理结果。有先于实盘且已由另一名仓库人员核实的凭证时，系统校验精致单号、批次和件数，符合条件后只冲回能解释的原盘亏。缺少凭证或发生批次冲突时交由仓库复核。原实盘与调整单可继续查询。 [迟到订单与差额更正](./docs/plans/03-销售与库存.md)

| 接口 | 输入与结果 |
| --- | --- |
| `POST /api/v1/inventory/receipts` | 按批号提交实物商品、到货时间、件数、人民币采购单价、批次运费和其他费用。重复批号与内容一致时返回现有批次 |
| `POST /api/v1/inventory/catalog-receipts` | 用 `catalog_item_id` 选择入库商品。已关联时可提交所见的 `expected_link_id`。未关联时可传 `existing_product_id` 或 `confirm_new`。沿用原入库批号防重规则 |
| `GET` / `PUT /api/v1/inventory/batches/{id}/allocation` | 查询批次归属历史，提交承担店铺、变更依据、生效方式和所见版本 |
| `GET` / `PUT /api/v1/inventory/batches/{id}/cost` | 查询现行采购成本和更正记录，提交批次采购单价、整批运费和其他费用 |
| `POST /api/v1/inbound-charges/preview` | 预览各批原入库件数、分摊基数、承担金额和调整后的单件成本 |
| `GET` / `POST /api/v1/inbound-charges`、`GET /api/v1/inbound-charges/{id}` | 查询当前费用单和分摊明细，或按 `revision_id` 查历史版本。根据预览版本确认首次入账 |
| `POST /api/v1/inbound-charges/{id}/changes/preview`、`POST /api/v1/inbound-charges/{id}/changes` | 预览更正或冲销的逐批差额，确认后生成新版本 |
| `GET` / `PUT /api/v1/admin/provision-policy` | 查询和安排稳健商品日比例、新品日比例与累计上限 |
| `GET` / `PUT /api/v1/products/{id}/impairment-rule` | 查询和安排商品类型与安全库存 |
| `PUT /api/v1/products/{id}/local-sku` | 维护内部 SKU，提交 `local_sku` 和所见原值 `expected_sku`。按物料 ID 保存，编号在账套内唯一 |
| `PUT /api/v1/catalog/items/{id}/link` | 提交已有 `product_id`，或通过 `new_product` 填写 `name` 和 `local_sku`，创建物料并在同一事务内保存关联 |
| `PUT /api/v1/catalog/items/{id}/order-sku` | 提交已核实的 `store_id` 和 `sales_sku`。确认新品时可提交 `confirm_new`。在首单或待处理单重试时复用或建立实物档案 |
| `GET /api/v1/catalog/auto-links/preview`、`POST /api/v1/catalog/auto-links/evidence`、`POST /api/v1/catalog/auto-links/confirm` | 分页预览全部匹配结果，录入独立规格或原始来源依据，按预览版本一次确认并启用后续目录同步自动关联 |
| `PUT /api/v1/catalog/items/{id}/link-review` | 按预览中的关联 ID 和冲突版本保留或更换已关联的实物商品，填写复核依据 |
| `GET /api/v1/stores/{id}/sales-sku`、`PUT /api/v1/products/{id}/sales-sku` | 按店铺查询指定销售编码及其装量。创建时提交 `store_id`、`sales_sku` 和 `units_per_pack`，更正时另提交所见的 `expected_rule_id` |
| `GET /api/v1/inventory/products/{id}/stock-basis`、`POST /api/v1/stock-counts` | 读取批次可售余量、缺口和版本，再提交逐批实际可售数量 |
| `POST /api/v1/inventory/adjustments`、`POST /api/v1/inventory/adjustments/{id}/confirm` | 提交手工调整，按提交时的方式自动入账或由另一名复核员确认 |
| `POST /api/v1/stock-counts/{id}/evidence`、`GET /api/v1/count-reviews` | 登记按单号和批号核实的仓库凭证，查询补同步后的核对及更正结果 |
| `POST /api/v1/inventory/returns/preview` | 按原订单、商品、件数和实际回库时间查询可退批次、建议件数及原出库成本 |
| `POST /api/v1/inventory/returns/confirm` | 仓库确认退货，创建回库批次并按实际回库月冲回成本 |
| `POST /api/v1/inventory/returns/manual/confirm` | 凭证补录原成本、库龄和历史跌价。提交关联的 `order_id` 和 `component_id` 时，确认前校验订单与商品行一致 |
| `POST /api/v1/inventory/returns/{adjustment_id}/attribution` | 为已回库的待归属成本关联原销售拆分行 |
| `POST /api/v1/inventory/cancellations/preview`、`POST /api/v1/inventory/cancellations/confirm` | 仓库预览并确认未发货取消，依次冲本单缺口和恢复原批次，并在确认月冲回成本 |
| `POST /api/v1/sync/jingzhi/orders` | 接收脱敏的标准化订单，含来源账号、单号、店铺、付款时间、退款状态、整单金额和销售 SKU。仅明确已付款且未退款的订单可自动扣库。重复内容返回原订单 |
| `GET /api/v1/sales-orders/{id}` | 读取生效批次、每批件数、实际成本、暂估成本及剩余缺口。具备商品查看权限时返回原出库商品的当前名称和内部 SKU |
| `GET /api/v1/workspace/orders`、`GET /api/v1/stores/{id}/orders` | 按 `date_from`、`date_to` 查询日期范围。`date_basis=payment` 按付款日，`date_basis=refund` 按退款凭证当前版的实际日期并校验该店财务权限 |
| `GET /api/v1/sales-orders?store_id={id}&refund_review_state=pending` | 查询本店待财务确认的退款订单 |
| `GET /api/v1/sales-orders/{id}/refunds` | 查询原单币种、原金额、有效退款合计和已冲销记录 |
| `POST /api/v1/sales-orders/{id}/refunds` | 确认一笔原币退款及实际退款日，返回退款编号及商品分摊汇总 |
| `POST /api/v1/sales-orders/{id}/refunds/{refund_id}/allocations` | 按原单明细补分配已确认的历史退款 |
| `GET /api/v1/inventory/products/{id}/balance` | 核对账面结存、批次余量和未补数量 |
| `GET /api/v1/reports/store-profit-loss?store_id={id}&month=YYYY-MM` | 查询单店人民币损益月报，查看整单实收、已确认退款、净收入、FIFO 成本及计入费用 |
| `GET /api/v1/sales-orders/{id}/payment-time-changes`、`POST /api/v1/sales-orders/{id}/payment-time-changes/{revision}/review` | 查询付款时间更正记录及复核待生效版本 |
| `GET /api/v1/sales-orders/{id}/detail-changes`、`POST /api/v1/sales-orders/{id}/detail-changes/{revision}/review` | 查看改量和换商品记录，由仓库复核待处理版本 |
| `PUT /api/v1/sales-orders/{id}/refunds/{refund_id}`、`GET /api/v1/sales-orders/{id}/refunds/{refund_id}/versions` | 更正已确认退款的金额和实际日期，查询同笔退款的历次版本 |
| `POST /api/v1/sales-orders/{id}/refunds/{refund_id}/reversal` | 财务填写原因后冲销误录退款，保留原版本，重算原退款月 |
| `GET /api/v1/sales-orders/{id}/refund-withdrawals`、`POST /api/v1/sales-orders/{id}/refund-withdrawals/{revision}/review` | 查看精致退款撤回复核，逐笔保留或冲销已确认退款 |
| `GET /api/v1/sales-orders/{id}/amount-refund-reviews`、`POST /api/v1/sales-orders/{id}/amount-refund-reviews/{revision}/review` | 查看整单金额与已确认退款的冲突，核对后保留原账或采用新金额 |
| `GET` / `PUT /api/v1/stores/{id}/currency` | 查看交易币种现行配置与历史，按生效日期保存新版本 |
| `PUT /api/v1/stores/{id}/display-alias` | 更新或清空店铺显示名，提交 `display_alias` 和所见原值 `expected_alias` |
| `GET /api/v1/stores/{id}/report-rates/{month}`、`GET` / `PUT /api/v1/stores/{id}/report-rates/{month}/{currency}` | 按店铺、业务月和币种查询生效汇率、手动填写或恢复自动 |
| `GET /api/v1/reports/store-profit-loss/versions`、`GET /api/v1/reports/store-profit-loss/versions/{revision_id}` | 按店铺和月份查询版本列表与已保存的月报 |
| `GET /api/v1/reports/store-profit-loss/comparison` | 按同店同月的两个版本查询各项金额和差额 |
| `GET /api/v1/reports/store-profit-loss/versions/{revision_id}/export` | 导出指定版本的 Excel，含原版金额和确认信息 |
| `GET` / `POST /api/v1/reports/store-profit-loss/confirmation` | 预览并确认本店月报，保存确认时间和操作人 |
| `GET /api/v1/reports/product-margin?store_id={id}&month=YYYY-MM` | 查询本店各商品当月的实收分摊、退款分摊、FIFO 成本和毛利 |
| `GET /api/v1/reports/impairment?month=YYYY-MM` | 查询商品跌价，按全部批次、承担店铺或未分配筛选，带 `product_id` 时查询批次明细 |
| `GET /api/v1/reports/unattributed-returns?month=YYYY-MM` | 逐月查询已回库且待核实原销售的凭证明细、数量和成本 |

金额通过十进制字符串传输，件数使用整数，业务时刻携带时区偏移。订单 API 与定时进程共用扣库和成本逻辑。

销售信息默认不限付款日期。按账套时区筛选付款日时包含起止两天。退款订单按订单列示，行内区分已核实件数和待核实原因。原财务退款接口与商家实物退款统计分别保留。

实物商品的内部 SKU 由拥有 `catalog.product_sku.manage` 的账号维护。批次列表、采购入库、盘点和手工回库可以按编号查货。匹配原批次时从原出库商品直接读取内部 SKU。改码后更新首批资料中的商品编号及拆分引用再重跑初始化。复用已经腾出的 SKU 时，初始化校验现有商品和精致映射。店铺别名由拥有对应店铺 `store.alias.manage` 的账号维护，清空后按原名显示。月报版本和版本导出读取确认时保存的报告。

## 启动精致定时同步

先应用 Alembic 至 `0037_merchant_onboarding`，准备业务启用设置、启用的任务操作人 `FIFO_ACTOR_LOGIN` 和共享数据库 `FIFO_DATABASE_URL`。API 与同步进程使用同一份独立的 `FIFO_MERCHANT_KEY`。用 `cryptography.fernet.Fernet.generate_key()` 在部署环境生成并妥善备份，密钥不得随库或代码保存。密钥丢失将无法解密已绑定的商家凭据。

1. 管理员在「系统设置 → 精致账号」新增账号，可同时绑定 FIFO 用户，也可以稍后绑定。新版账号默认从订单自动发现店铺。升级前的账号沿用原有已启用来源，管理员核对后可开启自动发现。认证和同步进度按账号维护。首次配置将之后提交的盘点差异、调入、调出、退货设为直接生效。
2. 在同一页面选择「分配店铺」，从账号的已绑定用户中选择负责人。分配覆盖本店的历史及后续订单、退款、同步异常核实和退货确认。一个用户可绑定多个账号，一店可由多人负责。解绑收回该账号授予的店铺权限，其他分配及独立角色授权继续有效。仓库操作仍由用户的共享库存角色授予。
3. 先同步目录和订单，核实首单发现的店铺、销售编码、实物及每份件数。无人负责的启用店铺照常同步和记账。来源冲突时在精致账号页面核实店铺来源，待重拉结果确认后继续处理。

```powershell
uv run --locked python -m fifo_app.jingzhi_sync --once --stream catalog
uv run --locked python -m fifo_app.jingzhi_sync
```

默认每 15 分钟读取一次，`JINGZHI_INTERVAL_MINUTES` 可调整。`FIFO_JINGZHI_HISTORY_DAYS` 默认为 3，每日回查近期窗口，并轮流复查较早已发现的待打包、已打包、交易完成或退款订单，每轮最多额外检查三个付款日期。设为 0 会停用这项回查。无进度时从业务启用时间向前追溯上述天数，已有进度按游标续跑。更早且从未发现的订单需要按原付款日期显式补查。绑定时间不截断跨期发货。来源漏返某笔旧单时记录到订单异常并继续回查其他日期。请求或分页异常保留回查游标，等重试成功再推进。

`--once` 只执行到期任务，`--account-id` 限定来源账号。获准补拉时可同时指定 `--from-time` 和 `--to-time`，使用带时区的整秒时间，补拉会实际记账。分页失败会保留上次成功时间。双账号的来源单号通过 `merchant_order_source` 对应到店铺订单。同店同平台单号或平台单号缺失但付款时间一致的跨账号候选，由管理员或有本店授权的人员在「销售 → 同步异常」核实。重新同步会按原付款时段读取最新状态。店铺身份已清楚而商品或期初仍待补齐时，待处理订单继续进入重试。执行进度使用 `sync_checkpoint`、`sync_run` 和 `sync_issue`，核实记录保存于 `merchant_order_review`。

原地切换时，商家同步按店铺、精致单号和可用的平台单号核对历史订单。已扣库的原单只关联商家同步记录，未扣库的原单按商家发货规则继续处理。有多个候选或单号冲突时暂缓入账。页面同步摘要只汇总已启用且已绑定的商家账号。接口字段和状态证据见[精致接口清单](./docs/plans/07-精致与钉钉OA接口字段清单.md)，库存口径见[销售与库存](./docs/plans/03-销售与库存.md)。

本地回归使用一次性 MySQL 和模拟商家，无需真实精致凭据。

```powershell
uv run --locked python -m unittest discover -s tests -p test_merchant.py -v
```

商家端回归以 `tests/test_merchant.py` 为入口，沿用 `tests/test_fifo_api.py` 中的隔离库、迁移及 HTTP 会话。真实接口样本和待核实字段见接口清单 M01 至 M07。回归覆盖登录成功码与认证重试、组合商品展示行去重、历史编码核对、无更新时间的状态保护、缺失映射补齐后重试、跨店同号隔离及待处理记录防重。

| 阶段 | 验收重点 | 代表用例 |
| --- | --- | --- |
| 1 连接 | 并发过期仅重登一次，限流不重登，跨页重复与中断重跑 | `test_merchant_http`、`test_overlap_and_retry` |
| 2 用户 | 复用账号、管理员权限、未授权店铺、换绑失败回滚 | `test_merchant_admin_and_restricted_store`、`test_merchant_invalid_login_and_page_failure` |
| 3 商品 | 别名、实物倍数、多行缺映射整单暂缓，补齐后重试 | `test_merchant_multiple_sources_and_missing_parts` |
| 4 库存 | 发货前不占库、重复投递只出库一次、跨盘点和较早订单复查 | `test_merchant_count_between_payment_and_shipping`、`test_history_rechecks_unpacked_and_skips_unseen` |
| 5 退款 | 三店退款 2、1、4 件，授权两店看 3 件，第三店看 4 件，管理员看 7 件。收回第二店权限后原会话看 2 件 | `test_merchant_three_shops_and_overlapping_permissions`、`test_merchant_partial_refund_permissions` |
| 6 录入与日志 | 直接生效、陈旧库存版本拦截、日志写入失败回滚 | `test_merchant_count_direct_and_rollback` |
| 7 连续业务 | 库存 10 件，打包出库 2 件后余 8，退款后仍为 8，实收回库后为 10。撤销只回退统计 | `test_merchant_inventory`、`test_migration_and_api_access` |

## 接入钉钉 OA 经营费用

对新项目的独立 MySQL 库运行 `uv run --locked alembic upgrade head`。设置 `FIFO_DATABASE_URL` 和 `FIFO_ACTOR_LOGIN`，给操作用户授予全局 `expenses.sync`，给店铺费用使用者按范围授予 `expenses.read`、`expenses.write` 和 `expenses.payroll`。薪资查询和调整需要对应店铺的薪资权限。

配置 `OA_EXPENSE_API_BASE_URL` 时，通过既有经营费用接口取数，使用 `OA_EXPENSE_API_CORP_ID` 和 `OA_EXPENSE_API_TOKEN`。基址为空时，可以沿用旧项目的 `OA_DB_HOST`、`OA_DB_PORT`、`OA_DB_DATABASE`、`OA_DB_USER`、`OA_DB_PASSWORD` 和 `OA_EXPENSE_API_CORP_ID`，对 OA 审批归档库执行只读查询。两种来源均可通过进程环境设置，或用 `--legacy-env` 读取旧配置。直连使用 OA 库只读账号，归档流程与旧版默认值不同时设置 `OA_EXPENSE_PROCESS_CODE`。

```powershell
uv run --locked python -m fifo_app.oa_sync --from-month 2026-08 --to-month 2026-09
```

费用按 OA 返回的月份归集。工资、个税、公司社保公积金合计为 `payroll`，与 `shared_admin` 一起按当月有效的 `oa_store_mapping` 归店。场地费均分后保存名单和金额。当前月首次分摊使用启用店铺。历史月首次分摊需要财务确认当月名单，已有名单的月份补拉时沿用原名单。指定历史名单时按一个月执行。

直连时，中国工资优先按表单的费用所属月份或事项说明明确的工资月份归集，缺省时使用申请月份。指定流程应包含可识别的经营费用表单。某月费用明细有取数告警时，该月保留上次有效费用并标记待核对，同批次其余正常月份继续发布。归属月份无法确定的告警会将本次请求的月份列入核对范围。

```powershell
uv run --locked python -m fifo_app.oa_sync --from-month 2026-08 --office-store 1 --office-store 2 --reason '核对 8 月实际承担店铺'
```

- `GET /api/v1/stores/{id}/expenses?month=YYYY-MM` 查询 OA 参考额、手填额、生效额、两个版本号及取数状态。
- `PUT /api/v1/stores/{id}/expenses/{month}/{category}` 提交 `override` 或 `clear`，并带上查询所得的 `revision`、`oa_revision`、唯一请求号 `request_key` 和原因 `reason`。覆盖用十进制字符串传入金额。清空时金额为空，恢复当月最新有效 OA 份额。

真实验收可以从已配置的 OA 接口或 PostgreSQL 只读归档读取 2026 年 8 月场地费样本，在一次性 FIFO 库核对归月、两店尾差、覆盖和清空。具备样本及相应配置时，可设置 `FIFO_TEST_OA_LIVE=1`，运行 `uv run --locked python -m unittest discover -s tests -v -k live_oa`。常规测试使用可控样本核对其他费用的归月和分摊。

## 查看店铺损益月报

给对应店铺的使用者授予 `reports.profit_loss.read` 和 `expenses.payroll`。通过本地 API 的 `GET /api/v1/reports/store-profit-loss?store_id=1&month=2026-06` 读取月报。损益为当月整单实收减当月已确认退款、净销售成本、生效经营费用和当月新增跌价。结果以人民币显示并保留外币原额。销售按付款月汇率折算，退款沿用原币并按实际退款月汇率折算。

每次实时查询读取同一数据库快照下的已提交数据。财务确认退款、仓库确认回库或未发货取消、日计提入账和费用修改后，重新查询即可看到相应月份的损益。常规跌价与取消补提分列在店铺损益。

在「报表 → 店铺损益」选择店铺和月份，有 `reports.profit_loss.confirm` 权限的用户可以核对并确认月报。首版确认后，成本、跌价或其他已接入的重算改变本月账面结果时，系统自动保存待确认的新版本。打开「月报版本」可以查看任一版的销售成本、跌价、损益和确认状态。[月报确认和自动留版](./docs/plans/04-商品毛利与店铺损益.md)

在「月报版本」先选择基准版，再选择对比版。页面按对比版减去基准版逐项显示差额。具备该店导出权限时，可以从版本明细或对比页下载所选版本的 Excel。[月报对比与导出](./docs/plans/04-商品毛利与店铺损益.md)

### 维护店铺月汇率

打开「报表 → 店铺损益 → 月汇率」，选择店铺、核算月份与原币。汇率填写每 1 单位原币折合的人民币金额。手动汇率从保存起应用到该店该月，月末当天仍显示为暂估。恢复自动后使用同月有效报价。已确认月份有生效变动时自动留存新版。[汇率规则](./docs/plans/04-商品毛利与店铺损益.md)

月末报价任务沿用服务的 `FIFO_DATABASE_URL` 和 `FIFO_ACTOR_LOGIN`。给任务账号授予 `reports.fx.sync` 后可运行，默认每 6 小时检查一次。历史补查可指定月份。

```powershell
uv run --locked python -m fifo_app.fx_sync
uv run --locked python -m fifo_app.fx_sync --once --month 2026-10
```

### 维护店铺交易币种

在「系统设置 → 店铺资料」打开所选店铺的「维护交易币种」，设置币种及生效日期。`store.currency.manage` 可按店铺授予。日期以账套时区为准，保存后可查看历次变更。新同步订单按付款日匹配币种，含补同步的迟到单。已入账记录沿用当时冻结的版本，退款沿用原订单币种，并按实际退款月份的汇率折算。

```powershell
uv run --locked python -X utf8 -m unittest discover -s tests -v -k store_profit_loss
```

测试通过模拟回包接入精致与 OA，在独立的本地 MySQL 跑通付款月归属、跨批次成本、手工覆盖和最新 OA 金额恢复。

## 确认退款并核对归月

给对应店铺的财务用户授予 `sales.refund.confirm`。精致确认已退款时生成待办。对已识别的原单，即使精致明细暂时为空，也可依据一致的精致单号、平台和平台单号记录退款标记。

精致明确撤回标记时，已确认退款继续入账。财务在「销售信息 → 退款撤回复核」提交凭证核对结果，所选冲销按实际退款月更新产品毛利和店铺损益。

精致新整单金额低于生效退款合计时，已入账销售单进入「金额与退款复核」。采用候选金额前须核实当前退款，原销售月按核准金额更新实收及损益。

先读取原单的 `GET /api/v1/sales-orders/{id}/refunds`，再向同一路径提交 `POST`。填写原币的正数退款额 `amount` 和实际退款日 `refunded_on`。同时提交查询返回的 `order_revision_no`、`expected_refund_count` 及一个唯一的 `request_key`。使用相同请求键重试会取得同一笔退款。退款合计超出原单已知实收时返回待核对提示。

确认时按原单保存的组合拆分件数分摊，赠品不参与。`allocated_amount` 和 `unallocated_amount` 之和等于原币退款额。有可靠拆分依据时，尾差按余数分配到原单商品，结果写入 `refund_allocation`。缺少依据时，整笔退款先计入店铺月报，产品毛利月报单列待分配金额。

升级前已确认的待分配退款，可使用 `POST /api/v1/sales-orders/{id}/refunds/{refund_id}/allocations` 按已冻结的原单明细补分配，调用者需要相同的财务权限。接口保留原金额、实际退款日和确认记录，重复调用返回生效结果。原单商品依据仍不足时，继续保留待分配金额。

## 核对产品毛利

给对应店铺的使用者授予 `reports.product_margin.read`。查询 `/api/v1/reports/product-margin?store_id=1&month=2026-10`，可查看当月各商品的人民币实收、退款、净收入、FIFO 成本和毛利。分页使用 `limit` 和上页返回的 `next_after_product_id` 作为下一页的 `after_product_id`。`unallocated_revenue_cny` 和 `unallocated_refunds_cny` 是当月待分配金额。跨店汇总 `/api/v1/reports/product-margin/summary` 按授权店铺汇总并单列这两项，店铺明细返回各自的核算状态和原因。

实收以原单 `orderPrice` 按正价实物件数分摊，归付款月。退款沿用原单币种，按实际退款日归月。产品毛利按净收入减净销售成本，只有退款或回库的月份也展示受影响的商品。赠品成本归原销售月，实物回库由仓库独立入账。

```powershell
uv run --locked python -X utf8 -m unittest discover -s tests -v -k test_refund
```

## 确认可追溯退货

应用 Alembic 迁移后，为仓库人员配置原销售店铺的 `inventory.return.confirm` 权限。查看退货成本另需 `inventory.return.cost.read`。当前确认入口使用 `warehouse_policy` 中 `kind=return` 的生效策略，已授权的单人确认策略为 `direct`。设为双人审批时，该入口返回 `return_dual_approval_required`。

1. 向 `/api/v1/inventory/returns/preview` 提交 `order_id`、`product_id`、`quantity` 和带时区偏移的实际回库时间 `received_at`。已辨认原批次时可填 `origin_batch_id`。接口返回可退数量、来源批次、成本和 `preview_version`。
2. 确认预览后，向 `/api/v1/inventory/returns/confirm` 提交同一组参数，附上 `preview_version`、仓库凭证号 `return_reference` 和请求键 `request_key`。重复确认返回已有调整单。来源变化时重新预览。
3. 通过原销售店铺的报表核对回库月。`return_cost_reversal_cny` 是正数冲回额。`net_sales_cost_cny` 是 `fifo_sales_cost_cny` 扣除该冲回额后的净成本。回库日期以系统业务时区归月，确认时间独立留痕。

当前路径处理可匹配原出库、人民币计价的实物退货，保留历史在库天数和可沿用的跌价承担店铺。存在历史跌价转销金额或缺少可靠成本依据的来源进入复核。回库批次按本次实际回库时间重新参与 FIFO，原单已有的未补缺口由采购入库继续匹配。

```powershell
uv run --locked python -X utf8 -m unittest discover -s tests -v -k test_matched_return
```

## 补录退货历史资料

手工确认使用 `inventory.return.manual.confirm` 全局权限和已生效的 `return` 仓库审批策略。关联原销售时同时检查原店铺的 `inventory.return.confirm`。待归属清单由 `reports.returns.unattributed.read` 授权。

1. 向 `/api/v1/inventory/returns/manual/confirm` 提交 `product_id`、实际回库时间 `received_at`、`quantity`、`original_unit_cost`、`prior_stock_days`、`restored_provision`、凭证行号 `return_reference`、补录依据 `evidence` 及 `request_key`。单位成本和本次恢复的跌价总额用人民币十进制字符串，已核实为零时填写 `0`。可填已核实的 `component_id` 或 `origin_batch_id`。
2. 已核实原销售拆分行时，确认后同步计入该店实际回库月的产品毛利和损益。缺原销售时先完成实物回库和历史跌价恢复，成本进入 `/api/v1/reports/unattributed-returns?month=YYYY-MM`。清单按月返回总额和可分页的凭证明细。
3. 补齐原销售依据后，向 `/api/v1/inventory/returns/{adjustment_id}/attribution` 提交 `component_id` 和核实依据 `evidence`。成本转入原回库月份，沿用原回库批次和恢复跌价流水。凭证行和请求键防止重复入库。

```powershell
uv run --locked python -X utf8 -m unittest discover -s tests -v -k test_manual_return
```

## 确认未发货取消

在「库存信息 → 未发货取消」中选择原销售商品行。仓库填写本次取消件数、凭证号及核实依据，勾选这些件数尚未发货。预览按本单缺口、原批次的顺序列出冲回来源。确认后沿用原批号，重复提交同一凭证时返回原记录。店铺权限 `inventory.cancel.confirm` 授权确认，`inventory.cancel.cost.read` 授权查看冲回成本。现有角色可在系统设置里单独授予这两个权限。

产品毛利和店铺损益在确认月分别列出实际和暂估成本冲回。原销售月保留已入账的成本，采购只补尚未取消的缺口。接口字段和复核边界见[销售与库存](./docs/plans/03-销售与库存.md)。

恢复实物时，原批次继续计龄。待发期间的新增跌价在确认月份一次入账，店铺损益的「其中未发货取消补提」可以核对。成本查看权限同时控制确认结果中的补提和原准备恢复金额。

## 启动商品跌价日计提

应用 Alembic 迁移后，给 `FIFO_ACTOR_LOGIN` 对应的任务账号授予全局 `inventory.provision.run`。独立任务在账套时区每日 01:00 后结算已结束的业务日，间隔一分钟检查进度。首次运行可指定起算日期。省略时从首次可结算的业务日开始，之后续跑已有进度。

```powershell
uv run --locked python -m fifo_app.daily_provision
uv run --locked python -m fifo_app.daily_provision --once --from-date 2026-11-28 --through 2026-11-30
```

第二条适用于尚未指定起算日的本地账套，也可用 `--once --through YYYY-MM-DD` 补跑已结束的业务日。批次承担店铺、商品规则和跌价参数读取各业务日生效版本。报表可核对「其中常规日计提」与「其中未发货取消补提」。已结日期的库存依据变化时，任务列出待复核商品并保留原流水。计算与锁定边界见[销售与库存](./docs/plans/03-销售与库存.md)。

在「报表 → 商品跌价」选择月份和承担店铺。点击某件商品的批次数可核对库龄、期初、计提、转销、恢复及期末余额。店铺视图的本月新增跌价应与同月店铺损益一致。具有公司查看权限时可以单独筛选未分配流水。

### 配置计提比例、上限和商品规则

在「系统设置 → 跌价参数」设置稳健商品和新品的日计提比例及单件累计上限。商品列表不再提供跌价配置入口。原商品规则接口保留。参数按账套日期默认次日生效，可选择更晚日期。已安排的日期可追加新版，同日采用最新版本。

全局参数和商品规则分别授权。默认日比例为稳健商品 1%、新品 0.5%，累计上限为 90%。安全库存用于稳健商品。下调上限时，达到新上限的商品暂停新增计提，原准备余额继续结转。[业务口径](./docs/plans/01-架构与业务规则.md)

### 配置批次跌价承担店铺

采购入库可直接选店，也可留空。之后在「库存信息 → 入库批次 → 配置承担店铺」指定店铺。首次指定追溯到业务入库日。再次修改默认从修改日生效，可切换为追溯到入库日。选择多家店铺时按去重后的店数均摊。

角色需具有全局权限 `inventory.batch_allocation.manage`。保存后可查看归属版本记录，报表下次查询会读取生效份额。修改日交接的未转销准备计入商品跌价报表的「其他变动」。[批次归属与计提实现](./docs/plans/03-销售与库存.md)

### 更正采购成本

在「库存信息 → 入库批次 → 更正采购成本」录入更正后的采购单价及整批费用，并填写更正依据。页面分别展示费用单分摊的运费和其他费用。更正后的整批金额须覆盖相应的生效分摊。调减分摊请更正或冲销费用单。操作要求全局权限 `inventory.batch_cost.manage`。

更正按原入库件数分摊到已售和在库商品。销售成本、产品毛利、店铺损益和跌价以原业务月份更新。回库和未发货取消沿实际回库月或确认月更新对应冲回。批次可核对更正前后金额、实物数量和剩余库存成本。[成本版本与重算](./docs/plans/03-销售与库存.md)

### 分摊多批次入库费用

在「库存信息 → 入库批次」点「分摊入库费用」，填写人民币账单，选择采购批次和分摊依据后预览并确认。默认使用原入库件数。按重量或体积时填写各批总千克数或总立方米数，按货值时由系统用采购单价乘原入库件数。点击批次行的「费用明细」可展开当前分摊。页头的「查看费用单」用于查询、更正或冲销账单。返回入库批次时恢复原筛选和页码。这些操作需要 `inventory.batch_cost.manage` 权限。

各批份额合计等于费用总额。已售部分归原销售月，其余进入剩余库存成本。重复提交返回已入账的费用单。[分摊口径与接口](./docs/plans/03-销售与库存.md)

费用单详情可更正总额、分摊依据和所选批次，也可冲销当前生效金额。填写依据并核对逐批差额后确认。系统保留原单和历次版本，将差额追溯至原销售月成本、剩余库存成本和跌价。库存数量和原出库批次沿用原记录。[更正与冲销](./docs/plans/03-销售与库存.md)

## 建议评审顺序

先看[架构与业务规则](./docs/plans/01-架构与业务规则.md)开头的跨店销售示例，再看[架构图](./docs/plans/diagrams/02-review-arch.png)和[订单、批次与店铺 ER 图](./docs/plans/diagrams/04-order-items-er.png)。最后对照数据库设计末节的验证结果，核对历史结存、成本和利润能否分开追溯。

| 文档 | 重点 |
| --- | --- |
| [01　架构与业务规则](./docs/plans/01-架构与业务规则.md) | 五个页面、业务边界、数据流、旧代码依据、核算案例和九项已确认规则 |
| [02　商品同步与权限](./docs/plans/02-商品同步与权限.md) | 精致目录、店铺资料与币种、销售编码、组合赠品、同步恢复、用户角色、权限范围、日志与 API |
| [03　销售与库存](./docs/plans/03-销售与库存.md) | 交易版本、财务确认退款及分摊、批次成本、负库存、取消、盘点、回库及追溯重算 |
| [04　商品毛利与店铺损益](./docs/plans/04-商品毛利与店铺损益.md) | OA 取数、费用覆盖、汇率、月报发布和历史快照 |
| [05　数据库设计](./docs/plans/05-数据库设计.md) | 模块边界、事务、约束、并发与恢复、验证结果和实施顺序 |
| [06　数据字典](./docs/plans/06-数据字典.md) | 建表草案、应用迁移差异、结存视图、主外键、索引和检查条件 |
| [07　精致与钉钉 OA 接口字段清单](./docs/plans/07-精致与钉钉OA接口字段清单.md) | [离线筛选](./docs/plans/index.html#c7-3) · [下载 CSV](./docs/plans/07-精致与钉钉OA接口字段清单.csv) · [精致实测](./docs/plans/index.html#c7-1) · 订单金额、退款状态、费用缺口和筛选对照 |
| [图册与可编辑源文件](./docs/plans/diagrams/README.md) | 17 张业务图与架构图，1 张完整物理 ER 图和 7 张分组 ER 图 |

## 设计边界

- 精致商家端按打包状态和发货时间扣减共享库存。整单或商品行的退款件数单独统计，退款和撤销均不改实物库存。
- [店铺资料](./docs/plans/index.html#c2-6)维护交易币种，订单按付款日保存适用币种。[财务确认退款](./docs/plans/index.html#c1-19)时逐笔填写金额和实际退款日期，按原店铺在退款发生月冲减收入。
- 销售归原店铺，跌价按批次分给指定店铺。毛利按出库成本计算，店铺损益仅扣本期新增跌价。历史重算保留已确认的原版。
- 技术栈为 FastAPI、SQLAlchemy 和 MySQL，后台工作进程与 API 共用业务规则。旧项目 `D:\product\FastAPIProject` 提供规则参考和本地接口配置。新库重新维护主数据和库存。
- 首版以精致 `orderPrice` 作为整单实收，按拆分后的非赠品实物件数均摊。不依赖商品行实收、交易费用或逐笔退款接口。详见[核算口径与实测结果](./docs/plans/index.html#c7)。

## 本地阅读与维护

保持目录结构，直接用浏览器打开 `docs/plans/index.html`。可搜索章节、表、字段和业务说明，查看关系、切换章节或打印当前章节。编辑各章 Markdown 和业务图 HTML，物理结构以 SQL 草案为准。图册、字典和阅读页用于评审。

在项目根目录可执行下列文档维护命令。日常查看无需这些工具。

```powershell
python -X utf8 docs/plans/tools/build_docs.py
python -X utf8 docs/plans/tools/verify_schema.py
```

- 首条命令使用 Python 3.12 和 `markdown-it-py` 4.0.0，依据 SQL 重新生成数据字典与 Mermaid 源文件，从第 07 章生成接口清单 CSV，更新离线阅读页并检查本地链接。修改建表语法时须同步检查解析器。业务图 PNG 由同名 HTML 单独渲染。如需在 CSV 中填写联调结果，请先另存副本，避免重新生成时覆盖。
- 第二条使用标准库、Docker 和本机已有的 `mysql:8.0.46` 镜像运行 66 项建表、约束、视图和样例运算检查。业务联调由上方的独立测试命令进行。
