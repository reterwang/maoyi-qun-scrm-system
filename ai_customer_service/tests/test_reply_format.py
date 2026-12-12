"""Narrow deterministic plain-text formatting cases; no model or runtime calls."""
import pytest

from app.reply_format import plain_reply


@pytest.mark.parametrize("source,expected", [
    pytest.param("## **费用说明** ###\n**399元/台**，*24小时*，__条件__ 与 _说明_。",
                 "费用说明\n399元/台，24小时，条件 与 说明。", id="headings-and-emphasis"),
    pytest.param("> - **先查看**\n>   1. `order_id`\n+ 后联系\n2) 补充资料",
                 "先查看\n  1. order_id\n后联系\n2) 补充资料", id="quotes-and-list-markers"),
    pytest.param("操作\n```text\norder_id = -5\n24小时 元/台\n```\n~~~\nA_B\n~~~\n结束",
                 "操作\norder_id = -5\n24小时 元/台\nA_B\n结束", id="closed-code-fences"),
    pytest.param("**请用 `order_id`** 和 ***完整资料***，值为 `a_b`。",
                 "请用 order_id 和 完整资料，值为 a_b。", id="nested-inline-presentation"),
    pytest.param('您好<kb doc="合成来源" chunk_id="x" kb_id="y" />，可办理。<KB doc="下一条"/>',
                 "您好，可办理。", id="kb-citations"),
    pytest.param('<kb doc="a > b"/>保留 <kb-extra/> 和 <keyboard/> 及 <kb broken',
                 '保留 <kb-extra/> 和 <keyboard/> 及 <kb broken', id="quoted-tag-and-non-kb-literals"),
    pytest.param("[查看方案](https://example.test/a_(b(c))?x=1&item=a_b#step-2)",
                 "查看方案：https://example.test/a_(b(c))?x=1&item=a_b#step-2", id="link-balanced-parentheses"),
    pytest.param("![操作说明](https://example.test/pic_(1).png#top)",
                 "操作说明：https://example.test/pic_(1).png#top", id="image-description-and-url"),
    pytest.param(r"[步骤\[一\]](https://example.test/a\(b\)#part)",
                 "步骤[一]：https://example.test/a(b)#part", id="escaped-link-delimiters"),
    pytest.param("[说明](<https://example.test/a_(1)#details>) 与 [**费用**](https://example.test/p)",
                 "说明：https://example.test/a_(1)#details 与 费用：https://example.test/p", id="angle-destination-and-label-formatting"),
    pytest.param("不完整 [说明](https://example.test/a_(1) 与 ![图](broken\n下行",
                 "不完整 [说明](https://example.test/a_(1) 与 ![图](broken\n下行", id="incomplete-links-stay-literal"),
    pytest.param("订单 order_id、a_b_c、x*y、2 * 3、#A-1、C#、A|B、-5、≥2、24小时、399元/台。\n-5不是列表\n---\n___",
                 "订单 order_id、a_b_c、x*y、2 * 3、#A-1、C#、A|B、-5、≥2、24小时、399元/台。\n-5不是列表\n---\n___", id="literal-symbols-numbers-and-units"),
    pytest.param("https://example.test/a_b_c/x*y*z#part-1?x=-5&v=24小时",
                 "https://example.test/a_b_c/x*y*z#part-1?x=-5&v=24小时", id="bare-url-remains-exact"),
    pytest.param("| 套餐 | 价格 | 时效 |\n| :--- | ---: | :---: |\n| **基础** | 399元/台 | 24小时 |\n| 标准 | -5元/台 | ≥2天 |",
                 "套餐：基础；价格：399元/台；时效：24小时\n套餐：标准；价格：-5元/台；时效：≥2天", id="table-preserves-cell-mapping"),
    pytest.param("套餐 | 条件 | 地址\n--- | --- | ---\n基础 |  | [详情](https://example.test/a_(b)#part)",
                 "套餐：基础；条件：；地址：详情：https://example.test/a_(b)#part", id="table-no-border-empty-cell-and-link"),
    pytest.param("| 套餐 | 价格 |\n| --- | --- |\n| 基础 | 399元/台 | 多一格 |",
                 "| 套餐 | 价格 |\n| --- | --- |\n| 基础 | 399元/台 | 多一格 |", id="malformed-table-width"),
    pytest.param("| 套餐 | 价格 |\n| -- | --- |\n| **基础** | 399元/台 |",
                 "| 套餐 | 价格 |\n| -- | --- |\n| **基础** | 399元/台 |", id="malformed-table-separator"),
    pytest.param("| 项目 | 项目 |\n| --- | --- |\n| 基础 | 399元/台 |",
                 "| 项目 | 项目 |\n| --- | --- |\n| 基础 | 399元/台 |", id="ambiguous-duplicate-table-labels"),
    pytest.param("| 套餐 | 价格 |\n| --- | --- |\n| 基础 | 399元/台 |\n| 未完成 |",
                 "| 套餐 | 价格 |\n| --- | --- |\n| 基础 | 399元/台 |\n| 未完成 |", id="whole-malformed-table-remains-unchanged"),
    pytest.param("", "", id="empty-reply"),
])
def test_plain_reply_preserves_content_and_is_idempotent(source, expected):
    result = plain_reply(source)
    assert result == expected
    assert plain_reply(result) == result
