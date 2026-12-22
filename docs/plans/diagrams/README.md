# ER 图与业务流程图

[项目首页](../../../README.md) · [数据库设计](../05-数据库设计.md) · [数据字典](../06-数据字典.md) · [按表查看外键](../index.html#relations)

## 物理 ER 图

[全部 66 张表的 Mermaid 源文件](./schema.mmd)由 [MySQL 建表草案](../database/schema.mysql.sql)生成。可用支持 Mermaid 的编辑器打开。阅读具体业务时建议按下表分组查看，每张分图包含本组全部向外引用，组外父表只展示主键。交互阅读页支持按表核对上游和下游的具体字段。

| 组 | 数据范围 | 本组表数 | 本组发出的外键 |
| --- | --- | ---: | ---: |
| 01 | [主体、权限与审计](./domain-01.mmd) | 12 | 12 |
| 02 | [同步与商品目录](./domain-02.mmd) | 11 | 13 |
| 03 | [订单、拆分与退款](./domain-03.mmd) | 9 | 24 |
| 04 | [批次、费用与数量](./domain-04.mmd) | 6 | 11 |
| 05 | [分配、缺口与跌价](./domain-05.mmd) | 8 | 26 |
| 06 | [盘点、取消与回库](./domain-06.mmd) | 9 | 32 |
| 07 | [店铺费用与月报](./domain-07.mmd) | 11 | 20 |

图中一条连线对应一个外键，连线标签按顺序列出子表列。双竖线表示恰好一条，圆圈表示允许零条，分叉表示多条。实线表示外键参与子表主键，虚线表示其余外键。字段中的 PK、FK 代表参与主键或外键，UK 代表单列唯一，复合唯一键和目标列以数据字典为准。视图不参与外键。

## 业务图与架构图

下表的图片可直接预览。每份 HTML 源文件均独立保存图形、文字与样式，可离线打开并编辑。图中只展示相关业务对象与字段，物理模型另包含版本、安全和复合外键列。修改业务图后请同步刷新同名 PNG 预览。

| 图号 | 主题与预览 | 可编辑图 | 所在章节 |
| --- | --- | --- | --- |
| 01 | [精致订单、共享库存和采购入库自动抵扣数据流](./01-matched-orders-flow.png) | [HTML](./01-matched-orders-flow.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 02 | [轻量进销存应用架构与后台任务](./02-review-arch.png) | [HTML](./02-review-arch.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 03 | [批次归属版本、跌价流水与承担店铺 ER 图](./03-provision-review.png) | [HTML](./03-provision-review.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 04 | [订单拆分、共享库存与店铺归属 ER 图](./04-order-items-er.png) | [HTML](./04-order-items-er.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 05 | [已排除待发商品的盘盈与无来源调增入账流程](./05-sellable-gain.png) | [HTML](./05-sellable-gain.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 06 | [回库成本、历史跌价与原出库的追溯关系](./06-return-cost-er.png) | [HTML](./06-return-cost-er.html) | [架构与业务规则](../01-架构与业务规则.md) |
| 07 | [精致目录、实物商品与赠品组合 ER 图](./07-gift-sku-er.png) | [HTML](./07-gift-sku-er.html) | [商品同步与权限](../02-商品同步与权限.md) |
| 08 | [用户、角色、操作权限与授权店铺 ER 图](./08-roles-er.png) | [HTML](./08-roles-er.html) | [商品同步与权限](../02-商品同步与权限.md) |
| 09 | [订单版本、精致交易费用与商品归属 ER 图](./09-fee-review.png) | [HTML](./09-fee-review.html) | [销售与库存](../03-销售与库存.md) |
| 10 | [精致订单、财务确认退款与商品分摊 ER 图](./10-prestart-returns.png) | [HTML](./10-prestart-returns.html) | [销售与库存](../03-销售与库存.md) |
| 11 | [入库费用单、批次分摊明细与入库批次 ER 图](./11-inbound-charge-er.png) | [HTML](./11-inbound-charge-er.html) | [销售与库存](../03-销售与库存.md) |
| 12 | [负库存暂估来源与实际成本匹配 ER 图](./12-cost-estimate-er.png) | [HTML](./12-cost-estimate-er.html) | [销售与库存](../03-销售与库存.md) |
| 13 | [仓库确认取消、成本冲回与原单来源 ER 图](./13-cancel-month.png) | [HTML](./13-cancel-month.html) | [销售与库存](../03-销售与库存.md) |
| 14 | [批次盘点、独立销售缺口与差额更正 ER 图](./14-negative-count.png) | [HTML](./14-negative-count.html) | [销售与库存](../03-销售与库存.md) |
| 15 | [钉钉 OA 月汇总、店铺分摊与手工费用 ER 图](./15-store-expense-er.png) | [HTML](./15-store-expense-er.html) | [商品毛利与店铺损益](../04-商品毛利与店铺损益.md) |
| 16 | [店铺币种、月报期间与汇率修订记录 ER 图](./16-month-fx.png) | [HTML](./16-month-fx.html) | [商品毛利与店铺损益](../04-商品毛利与店铺损益.md) |
| 17 | [月报期间、自动版本与报表快照 ER 图](./17-monthly-version-er.png) | [HTML](./17-monthly-version-er.html) | [商品毛利与店铺损益](../04-商品毛利与店铺损益.md) |
