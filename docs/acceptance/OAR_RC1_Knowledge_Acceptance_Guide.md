# OAR 0.2.0-rc1 基礎知識庫建設及驗收參考指南

**文件版本：1.0 \| 2026-12-24 \| 適用：RC1 / \#51 人工驗收**

本指南補充正式 RC1 驗收文件，不取代 \#51。所有規則為建議初稿，須由內部技術及安全負責人確認；不代表銀行正式政策。RC1 不自動建立或修改知識庫，亦不提供任意源碼讀取、Shell 或歷史記憶工具。無知識庫仍可進行基本 Diff Review。

## 1. 初始範圍與目錄

| Skill            | 類型      | 規則數 |
|------------------|-----------|-------:|
| general-review   | Mandatory |      8 |
| java-security    | Mandatory |      6 |
| java-concurrency | Optional  |      6 |
| db2-transaction  | Optional  |      6 |
| ibm-mq           | Optional  |      6 |
| 合計             |           |     32 |

建議外部配置目錄（請先確認實際安裝路徑）：

``` text
/fpp/oar/config/
  config.json
  capabilities/{qwen,deepseek}.json
  profiles/java-service.json
  skills/
    general-review/{SKILL.md,skill.json}
    java-security/{SKILL.md,skill.json}
    java-concurrency/{SKILL.md,skill.json}
    db2-transaction/{SKILL.md,skill.json}
    ibm-mq/{SKILL.md,skill.json}
```

每個 Skill 可另設 references/\*.md。根目錄只放 Skill 目錄及可選 README.md；拒絕 symlink、執行檔及未知 metadata keys。目錄由可信管理員維護，Review 帳號只讀。不要把內部知識提交到公開 OAR repo。

``` bash
cd /fpp/oar/config || exit 1
mkdir -p profiles skills/{general-review,java-security,java-concurrency,db2-transaction,ibm-mq}
```

## 2. 完整 Skill 文件（五組）

以下每組均提供完整的 skill.json 與 SKILL.md。Rule ID 必須穩定，新增規則時同步更新兩個文件。所有規則須依可見代碼證據及實際架構判斷，避免把建議當成無條件缺陷。

### 2.1 general-review

`skills/general-review/skill.json`

``` json
{
  "id": "general-review",
  "description": "通用代碼質量及可靠性",
  "tags": [
    "general",
    "reliability"
  ],
  "rule_ids": [
    "GEN-001",
    "GEN-002",
    "GEN-003",
    "GEN-004",
    "GEN-005",
    "GEN-006",
    "GEN-007",
    "GEN-008"
  ]
}
```

`skills/general-review/SKILL.md`

``` markdown
# 通用代碼質量及可靠性

## GEN-001 — 異常處理
不得靜默吞掉異常；合理處理、傳遞或記錄診斷信息。

## GEN-002 — 資源釋放
文件、Socket、DB Connection 等資源在正常及異常路徑均應正確釋放。

## GEN-003 — 輸入驗證
檢查外部輸入的 null、空值、格式及範圍。

## GEN-004 — 超時控制
外部服務調用應有合理超時，避免無限等待及線程耗盡。

## GEN-005 — 重試及冪等性
檢查重試上限及失敗處理，避免重複交易。

## GEN-006 — 日誌及診斷
保留足夠診斷信息，不記錄密碼、Token 或敏感客戶資料。

## GEN-007 — 向後兼容
檢查 API、配置及數據結構變更對現有使用者的影響。

## GEN-008 — 評審證據
只報告有代碼證據支持的問題；上下文不足須說明，不把推測當缺陷。
```

### 2.2 java-security

`skills/java-security/skill.json`

``` json
{
  "id": "java-security",
  "description": "Java 應用及銀行支付安全",
  "tags": [
    "java",
    "security"
  ],
  "rule_ids": [
    "SEC-001",
    "SEC-002",
    "SEC-003",
    "SEC-004",
    "SEC-005",
    "SEC-006"
  ]
}
```

`skills/java-security/SKILL.md`

``` markdown
# Java 應用及銀行支付安全

## SEC-001 — 身份與授權
檢查服務端身份及資源級授權，不信任客戶端傳入的權限或用戶 ID。

## SEC-002 — 注入防護
SQL 使用參數綁定；避免拼接不可信命令、查詢或路徑。

## SEC-003 — 敏感資料
避免硬編碼憑證；日誌、錯誤及回應不得洩露敏感資料。

## SEC-004 — 密碼學與 TLS
使用批准的加密及證書驗證機制；不得任意關閉 TLS 驗證。

## SEC-005 — 交易完整性
檢查金額、幣種、交易識別及重放防護；不信任未驗證的外部狀態。

## SEC-006 — 不可信內容
檢查反序列化、文件路徑及外部 URL 的信任邊界，限制可接受類型與目的地。
```

### 2.3 java-concurrency

`skills/java-concurrency/skill.json`

``` json
{
  "id": "java-concurrency",
  "description": "Java 併發及線程安全",
  "tags": [
    "java",
    "concurrency"
  ],
  "rule_ids": [
    "CON-001",
    "CON-002",
    "CON-003",
    "CON-004",
    "CON-005",
    "CON-006"
  ],
  "match": {
    "paths": [
      "*.java"
    ],
    "imports": [
      "java.util.concurrent"
    ]
  }
}
```

`skills/java-concurrency/SKILL.md`

``` markdown
# Java 併發及線程安全

## CON-001 — 共享狀態
檢查共享可變狀態的同步與安全發布；volatile 不保證複合操作原子性。

## CON-002 — 原子性
檢查 check-then-act、計數器及狀態轉移的競爭條件。

## CON-003 — 鎖與死鎖
檢查鎖順序、持鎖範圍及 finally 釋放；避免持鎖執行慢速 I/O。

## CON-004 — 線程池
檢查有界隊列、拒絕策略及關閉流程，避免無界資源增長。

## CON-005 — 取消與超時
檢查 Future、等待及中斷處理；不可無故吞掉 InterruptedException。

## CON-006 — 異步上下文
檢查 ThreadLocal 清理、交易上下文及異步結果的錯誤傳遞。
```

### 2.4 db2-transaction

`skills/db2-transaction/skill.json`

``` json
{
  "id": "db2-transaction",
  "description": "DB2 SQL、交易及鎖管理",
  "tags": [
    "java",
    "db2",
    "sql"
  ],
  "rule_ids": [
    "DB-001",
    "DB-002",
    "DB-003",
    "DB-004",
    "DB-005",
    "DB-006"
  ],
  "match": {
    "paths": [
      "*.sql",
      "*Dao*.java",
      "*Repository*.java"
    ],
    "imports": [
      "java.sql",
      "com.ibm.db2"
    ]
  }
}
```

`skills/db2-transaction/SKILL.md`

``` markdown
# DB2 SQL、交易及鎖管理

## DB-001 — 交易邊界
檢查 commit、rollback、autocommit 及框架管理交易的責任；不要假定每次都需手工 commit。

## DB-002 — 鎖與隔離
檢查隔離級別、長交易及鎖持有時間；依實際業務一致性要求判斷。

## DB-003 — SQL 安全
使用 PreparedStatement 或等效參數綁定；動態識別符使用允許清單。

## DB-004 — 資源管理
檢查 ResultSet、Statement、Connection 的生命週期及連線池歸還。

## DB-005 — 批次與效能
檢查無界查詢、N+1、批次大小及索引相關風險；缺少執行計劃時不斷言效能缺陷。

## DB-006 — 失敗及重試
區分死鎖、超時及其他 SQL 錯誤；僅在安全交易邊界重試，避免部分提交。
```

### 2.5 ibm-mq

`skills/ibm-mq/skill.json`

``` json
{
  "id": "ibm-mq",
  "description": "IBM MQ 消息可靠性、交易及異常處理",
  "tags": [
    "java",
    "mq",
    "messaging"
  ],
  "rule_ids": [
    "MQ-001",
    "MQ-002",
    "MQ-003",
    "MQ-004",
    "MQ-005",
    "MQ-006"
  ],
  "match": {
    "paths": [
      "*MQ*.java",
      "*Mq*.java",
      "*Jms*.java"
    ],
    "imports": [
      "com.ibm.mq",
      "javax.jms",
      "jakarta.jms"
    ]
  }
}
```

`skills/ibm-mq/SKILL.md`

``` markdown
# IBM MQ 消息可靠性、交易及異常處理

## MQ-001 — Transaction Boundary
檢查 MQ Commit、Backout 與業務交易邊界；不得意外確認未成功處理的消息。

## MQ-002 — 重複消息
消費端考慮重複投遞，避免重複不可逆業務操作。

## MQ-003 — Poison Message
檢查失敗消息重試上限及 Backout 策略，避免無限重試。

## MQ-004 — Timeout
檢查消息接收及 Request/Reply 等待上限。

## MQ-005 — Resource Lifecycle
檢查 Connection、Session、Queue 等資源在正常及異常路徑的生命週期。

## MQ-006 — 跨資源一致性
檢查 MQ 與 DB 一致性及補償機制；不得假定兩者天然原子。
```

## 3. References（可選）

例如新增 `skills/ibm-mq/references/request-reply.md`，內容為經批准的 MQ Request/Reply 設計規範；可先使用以下通用示例：

``` markdown
# Request/Reply
檢查 correlation ID、超時後的延遲回應、重複回應及狀態轉移；依實際交易協議判斷。
```

在 ibm-mq 的 skill.json 增加以下字段（保留原字段）：

``` json
{
  "references": [
    {
      "id": "request-reply",
      "path": "references/request-reply.md",
      "required": false,
      "description": "Request/Reply 超時及關聯規則"
    }
  ]
}
```

required=true 時隨 Skill 原子載入；false 時可延後由 get_reference 取得。此示例不增加初始 32 個 Rule IDs。

## 4. 配置及 Profile

先備份 config.json；以下是合併片段，不可直接覆蓋現有憑證、模型及其他配置。

``` json
{
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "java-security"
    ],
    "optional": [
      "java-concurrency",
      "db2-transaction",
      "ibm-mq"
    ],
    "match_optional": true
  },
  "profiles": {
    "root": "/fpp/oar/config/profiles",
    "default": "java-service",
    "projects": {}
  }
}
```

如只希望特定項目使用 Java Profile，可將 default 設為 null，並在 projects 中加入實際 project path 與 java-service 的映射。若已有 review.default_profile，須與 profiles.default 一致。

`profiles/java-service.json`：

``` json
{
  "version": 1,
  "id": "java-service",
  "default_model": "deepseek",
  "focus": "重點檢查功能正確性、交易一致性、安全、併發及異常處理。",
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "java-security"
    ],
    "optional": [
      "java-concurrency",
      "db2-transaction",
      "ibm-mq"
    ],
    "match_optional": true
  },
  "tool_protocol": "json"
}
```

模型配置中保留各 alias 原有字段，加入 capability_evidence（相對 config.json 目錄）：

``` json
{
  "models": {
    "qwen": {
      "capability_evidence": "capabilities/qwen.json"
    },
    "deepseek": {
      "capability_evidence": "capabilities/deepseek.json"
    }
  }
}
```

JSON 模式必須使用已驗證且 alias 匹配的 evidence。未具備 evidence 時先使用 tool_protocol=none 做單輪驗收，不得假造 evidence 或自動切換協議。已有內網 probe 結果仍須確認實際 JSON 文件及配置有效。

## 5. 離線檢查及實機 Review

先確認安裝包與正式 RC1-01 驗收一致。以下命令假設 OAR 已安裝並在 PATH，工作目錄及項目名稱按實際環境替換。

``` bash
export OAR_CONFIG=/fpp/oar/config/config.json
oar --version
oar skill-catalog --root /fpp/oar/config/skills
oar skill-load \
  --root /fpp/oar/config/skills \
  --mandatory general-review --mandatory java-security \
  --optional java-concurrency --optional db2-transaction \
  --optional ibm-mq --changed-path PaymentMQService.java
oar doctor --check config --llm mock --config "$OAR_CONFIG"
```

逐項確認退出碼為 0 才繼續。Catalog 應包含五個 Skill；Mandatory 兩個均載入；Optional 依匹配及預算選擇。\*.java 會廣泛匹配 Java 文件，MQ 文件可能同時選中 concurrency 與 MQ。fnmatch 並非 Java parser；imports 只匹配新增 diff 內容。未選中的獲准 Skill 可在 JSON 模式按需檢索。Manifest 應記錄實際供應、跳過原因、摘要及 Rule IDs。

### 5.1 Dry-run（先 DeepSeek，再 Qwen）

``` bash
oar review --project fps/payment --pr-number 123 \
  --repo /app/repos/payment --profile java-service \
  --model deepseek --config "$OAR_CONFIG" --debug
# 同一 PR 再以 --model qwen 執行，其他參數相同。
```

示例項目及 PR 不是真實資料。兩個 alias 各須 exit 0 + COMPLETED，且無 OneDev 寫入；INCOMPLETE/FAILED 不算功能通過。查看 stderr 的 profile、工具調用、Token、耗時，stdout 的中文報告。LLM 可以直接返回最終結果，沒有 tool call 不一定是失敗；動態檢索驗收須選擇能誘發檢索的測試 PR，記錄實際 get_skill/get_reference 證據，不假定必然發生。

### 5.2 Publication

只在已授權的專用測試 PR 上重用上述命令並加 --publish。OneDev 16.5.8 預期一條 Summary Comment，無 Native Inline。注意重跑可能產生額外評論及 LLM 調用。

## 6. 知識演進及治理

同一 Review 可返回 Knowledge Suggestions：add/update/remove、target、related_findings、title、proposed_content、rationale 及可選 rule_ids。目標是 Skill ID 或 skill_id/reference_id，不是文件路徑。沒有 Catalog 時建議可能省略。無效建議應隔離，不破壞有效 Findings。建議是可選的，沒有建議不代表 Review 失敗。

例如 KS1 建議為 ibm-mq 補充延遲回應處理，人工確認後新增 MQ-007 並同步 metadata。先審核是否與內部規範一致，再在內部 Git repo 提交 PR，保留來源、審核人、版本及變更原因。不得讓模型直接寫入知識庫。可用 AI 離線整理現有規範，但 RC1 沒有 knowledge-init 命令；該命令僅為後續構想。

## 7. 補充驗收 Checklist

所有狀態初始為 PENDING；此表不替代正式 RC1-01 至 RC1-15。記錄實際 archive SHA256、source commit、模型 alias、protocol、測試 PR、日期及證據（內部保存）。

| ID    | 驗收及預期                                                       | 狀態 / 證據 |
|-------|------------------------------------------------------------------|-------------|
| KB-01 | 五組文件、32 個 Rule IDs、JSON 合法、無 symlink                  | PENDING     |
| KB-02 | skill-catalog 五個 ID；skill-load 兩個 Mandatory 及合理 Optional | PENDING     |
| KB-03 | doctor 配置檢查成功；Profile、alias、evidence 正確               | PENDING     |
| KB-04 | DeepSeek dry-run exit 0 / COMPLETED / 零寫入                     | PENDING     |
| KB-05 | Qwen dry-run exit 0 / COMPLETED / 零寫入                         | PENDING     |
| KB-06 | 實際 JSON get_skill / get_reference 證據；受控預算               | PENDING     |
| KB-07 | Manifest 與 Rule 引用一致；catalog-only 不可引用                 | PENDING     |
| KB-08 | 建議為中文、合法目標、人工處理；知識文件不變                     | PENDING     |
| KB-09 | 專用 PR publish 一條 Summary；16.5.8 零 inline                   | PENDING     |
| KB-10 | 兩 alias telemetry、stdout/stderr 隔離、敏感資料不外洩           | PENDING     |
| KB-11 | 至少五個代表性真實 PR，記錄誤報、漏報及改進建議                  | PENDING     |
| KB-12 | 隔離測試配置中缺失 Mandatory 或無效 evidence，應拒絕成功發佈     | PENDING     |

驗證知識文件不變可在 Review 前後分別執行以下命令，保存到知識庫之外並比較（在 Bash 中使用 pipefail；任何讀取錯誤均須處理）：

``` bash
set -o pipefail
snapshot_skills() {
  (cd /fpp/oar/config/skills && \
    find . -type f -print0 | sort -z | xargs -0 -r sha256sum)
}
# Review 前
snapshot_skills > /tmp/oar-skills-before.sha256 || exit 1
# 執行已授權的 Review 後
snapshot_skills > /tmp/oar-skills-after.sha256 || exit 1
diff -u /tmp/oar-skills-before.sha256 /tmp/oar-skills-after.sha256
```

## 8. 來源及限制

基於 PR \#73 commit b9e0bde6f390c642e7f01c54b891133aef45c598 的文件契約：

- [docs/skills.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/skills.md)
- [docs/profiles.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/profiles.md)
- [docs/suggestions.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/suggestions.md)
- [docs/acceptance/0.2.0-rc1.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/acceptance/0.2.0-rc1.md)
- [samples/profiles/java-service.json](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/samples/profiles/java-service.json)

本指南未在內網 RC1 實際執行；規則、配置路徑及測試項目為建議。正式驗收仍以批准的 RC 安裝包、完整回歸及 \#51 人工批准為準。
