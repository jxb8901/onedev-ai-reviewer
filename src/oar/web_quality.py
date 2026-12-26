"""Project-fixed HTML rendering of #108 results."""
import html
import json
import re

from .analytics import quality_page


def filters(offset=0, pr=""):
    return ('<h1>品質概覽</h1><p>帳戶名稱可被冒用，並未驗證身分。僅供已核准的內網使用。</p>'
            '<form method="post"><label>OneDev 帳戶<input required name="username"></label>'
            '<label>合併請求編號（可留空）<input type="number" min="1" name="pr" value="{}"></label>'
            '<label>起始位置<input type="number" min="0" name="offset" value="{}"></label>'
            '<button>查詢</button></form>').format(html.escape(str(pr)), int(offset))


def dashboard(audience, fields):
    pr = fields.pop("pr", "")
    offset = fields.pop("offset", "0")
    if fields or not re.fullmatch("[0-9]{0,18}", pr) or not re.fullmatch("[0-9]{1,7}", offset):
        raise ValueError("invalid filter")
    page = quality_page(audience.config, audience.server, audience.project,
                        offset=int(offset), pr_number=int(pr) if pr else None,
                        include_findings=True)
    rows = page.pop("findings")
    metrics = page["page_metrics"]
    runs = page["run_metrics"]
    output = [filters(offset, pr), "<h2>本頁</h2>",
              "<p>評審 {} 次，發現 {} 項。兩者獨立分頁，未知值以 null 顯示。</p>".format(
                  runs["attributed_runs"], metrics["findings"])]
    for key, label in [("coverage", "回饋覆蓋率"), ("precision", "精確率"),
                       ("fdp", "誤報比例"), ("severity_accuracy", "嚴重程度準確率")]:
        output.append("<p>{}：{} / {}</p>".format(
            label, metrics[key]["numerator"], metrics[key]["denominator"]))
    output.append("<table><thead><tr><th>合併請求</th><th>評審</th><th>發現項</th>"
                  "<th>處置</th><th>原嚴重程度</th><th>修正</th></tr></thead><tbody>")
    for row in rows:
        output.append("<tr>" + "".join("<td>{}</td>".format(
            html.escape(str(row[k] or "—"))) for k in
            ("pr", "run", "finding", "status", "severity", "correction")) + "</tr>")
    output.append("</tbody></table>")
    if page["next_offset"] is not None:
        output.append("<p>下一頁起始位置：{}</p>".format(page["next_offset"]))
    output.append("<details><summary>模型、設定及知識版本分組與用量</summary><pre>" +
                  html.escape(json.dumps(page, sort_keys=True, indent=2)) + "</pre></details>")
    return "".join(output)
